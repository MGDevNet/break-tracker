"""B16 (IT 2026-11-20): a badge scan opens a confirmation window (no PIN). "Yes, send" records everyone at THEIR
scan time; Cancel / the 2-min timeout record nothing; rules are checked at scan time and again at confirm."""
import copy
import threading
import time as _t
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest

from breaktracker.store import SQL_DIR, Store
from breaktracker.web import service as svc
from breaktracker.web.app import create_app
from test_web import KIOSK, T0, env, login, scan  # noqa: F401

H = {"X-BT": "1", "X-BT-Version": "3"}
SHOTS = Path(__file__).resolve().parent.parent / "screenshots"


def wpost(e, url, body, app=None):
    return (app or e.app).test_client().post(url, json=body, headers=H, environ_base=KIOSK)


def add(e, aid, window=None, app=None):
    return wpost(e, "/api/scan/window/add", {"code": e.token(aid), "window": window}, app).get_json()


def confirm(e, window):
    return wpost(e, "/api/scan/window/confirm", {"window": window}).get_json()


def n_scans(e):
    return e.c.execute("SELECT count(*) AS n FROM bt_scan").fetchone()["n"]


def mk(e, n, last="Window (test)"):
    return [svc.add_associate(e.c, f"P{chr(65 + i)}", last) for i in range(n)]


def take_break(e, aid, start, minutes):
    rules = e.app.extensions["bt_rules"]
    svc.record(e.c, rules, aid, start, "scan")
    if minutes is not None:
        svc.record(e.c, rules, aid, start + timedelta(minutes=minutes), "scan")


# ---------------------------------------------------------------- 1 and 5 badges, scan-time timestamps
def test_one_badge_window_then_yes_records_at_the_scan_time(env):
    j = add(env, env.ana)
    assert j["result"] == "added" and j["action"] == "out" and j["name"] == "Ana Ramos (test)"
    w = j["window"]
    assert w["expires_in_s"] == 120 and w["out"] == 1 and w["in"] == 0
    assert [(r["name"], r["action"], r["break_no"], r["time"]) for r in w["rows"]] == [("Ana Ramos (test)", "out", 1, "6:00:00 PM")]
    assert "associate_id" not in w["rows"][0]                                  # public page: no ids
    assert n_scans(env) == 0                                                   # nothing recorded yet
    assert env.app.test_client().get("/api/scan/onbreak", headers=H, environ_base=KIOSK).get_json()["people"] == []
    env.clock.add(seconds=25)                                                  # the lead reads, then presses Yes
    r = confirm(env, w["token"])
    assert (r["result"], r["recorded"], r["skipped"], r["repeat"]) == ("confirmed", 1, 0, False)
    assert r["results"][0]["result"] == "out" and r["results"][0]["time"] == "6:00 PM" and r["results"][0]["confirm_s"] == 25
    s = env.c.execute("SELECT ts, method, entered_by, confirmed_at FROM bt_scan").fetchone()
    assert s == {"ts": T0, "method": "scan", "entered_by": None, "confirmed_at": T0 + timedelta(seconds=25)}
    assert env.c.execute("SELECT start_ts, out_method FROM bt_break").fetchone() == {"start_ts": T0, "out_method": "scan"}
    live = env.app.test_client().get("/api/scan/onbreak", headers=H, environ_base=KIOSK).get_json()["people"]
    assert [(p["name"], p["start"]) for p in live] == [("Ana Ramos (test)", T0.isoformat())]   # break started AT the scan
    # back in: the end is the scan time too
    env.clock.add(minutes=9, seconds=15)                                       # 9:40 after the out scan
    j = add(env, env.ana)
    assert j["action"] == "in" and j["window"]["rows"][0]["away_s"] == 580 and j["window"]["rows"][0]["over_s"] == 0
    env.clock.add(seconds=50)
    r = confirm(env, j["window"]["token"])
    assert (r["results"][0]["result"], r["results"][0]["this_s"]) == ("in", 580)
    b = env.c.execute("SELECT end_ts, duration_s, in_method, status FROM bt_break").fetchone()
    assert b == {"end_ts": T0 + timedelta(seconds=580), "duration_s": 580, "in_method": "scan", "status": "completed"}


def test_five_badges_mixed_list(env):
    rules = env.app.extensions["bt_rules"]
    ids = mk(env, 5)
    svc.record(env.c, rules, ids[3], T0 - timedelta(minutes=12, seconds=10), "scan")    # on break, over by 2:10
    svc.record(env.c, rules, ids[4], T0 - timedelta(minutes=4), "scan")                 # on break, 4:00
    tok = None
    for i, aid in enumerate(ids):
        j = add(env, aid, tok)
        assert j["result"] == "added"
        tok = j["window"]["token"]
        env.clock.add(seconds=3)
    w = j["window"]
    assert (w["out"], w["in"], len(w["rows"])) == (3, 2, 5)
    rows = {r["name"]: r for r in w["rows"]}
    assert rows["PD Window (test)"]["action"] == "in" and rows["PD Window (test)"]["away_s"] == 730 + 9
    assert rows["PD Window (test)"]["over_s"] == 130 + 9
    assert rows["PE Window (test)"]["away_s"] == 240 + 12
    assert [r["action"] for r in w["rows"]] == ["out", "out", "out", "in", "in"]
    r = confirm(env, tok)
    assert [x["result"] for x in r["results"]] == ["out", "out", "out", "in", "in"] and r["recorded"] == 5
    ts = {x["associate_id"]: x["ts"] for x in env.c.execute("SELECT associate_id, ts FROM bt_scan WHERE ts >= %s", (T0,)).fetchall()}
    assert [ts[a] for a in ids] == [T0 + timedelta(seconds=3 * i) for i in range(5)]       # each person's own scan time
    assert env.c.execute("SELECT count(*) AS n FROM bt_break WHERE status='open'").fetchone()["n"] == 3


# ---------------------------------------------------------------- duplicate, ✕, cancel
def test_duplicate_badge_is_not_added_twice_and_no_30s_debounce(env):
    j = add(env, env.ana)
    tok = j["window"]["token"]
    env.clock.add(seconds=2)
    d = add(env, env.ana, tok)
    assert d["result"] == "duplicate" and d["name"] == "Ana Ramos (test)" and len(d["window"]["rows"]) == 1
    env.clock.add(seconds=3)
    confirm(env, tok)
    env.clock.add(seconds=5)                         # oops: wrong person. 10 s later the same badge can go back in
    j = add(env, env.ana, tok)                       # (old window is closed: a new one opens)
    assert j["result"] == "added" and j["action"] == "in" and j["previous"] == "confirmed" and j["window"]["token"] != tok
    assert confirm(env, j["window"]["token"])["results"][0]["result"] == "in"
    assert env.c.execute("SELECT duration_s FROM bt_break").fetchone()["duration_s"] == 10


def test_x_removes_a_row_and_the_last_x_cancels(env):
    tok = add(env, env.ana)["window"]["token"]
    j = add(env, env.luis, tok)
    rows = {r["name"]: r["row"] for r in j["window"]["rows"]}
    r = wpost(env, "/api/scan/window/remove", {"window": tok, "row": rows["Luis Diaz (test)"]}).get_json()
    assert r["result"] == "removed" and [x["name"] for x in r["window"]["rows"]] == ["Ana Ramos (test)"]
    j = add(env, env.luis, tok)                                              # scanned again after the ✕: allowed
    assert j["result"] == "added" and len(j["window"]["rows"]) == 2
    rows = {r["name"]: r["row"] for r in j["window"]["rows"]}
    wpost(env, "/api/scan/window/remove", {"window": tok, "row": rows["Luis Diaz (test)"]})
    r = confirm(env, tok)
    assert [x["name"] for x in r["results"]] == ["Ana Ramos (test)"] and n_scans(env) == 1
    # a new window where every row is removed: closed as cancelled, nothing recorded
    tok = add(env, env.luis)["window"]["token"]
    rid = env.app.test_client().get(f"/api/scan/window?window={tok}", headers=H, environ_base=KIOSK).get_json()["window"]["rows"][0]["row"]
    r = wpost(env, "/api/scan/window/remove", {"window": tok, "row": rid}).get_json()
    assert r["result"] == "emptied"
    assert confirm(env, tok)["result"] == "cancelled" and n_scans(env) == 1


def test_cancel_records_nothing(env):
    tok = add(env, env.ana)["window"]["token"]
    add(env, env.luis, tok)
    r = wpost(env, "/api/scan/window/cancel", {"window": tok}).get_json()
    assert r == {"result": "cancelled", "rows": 2}
    assert wpost(env, "/api/scan/window/cancel", {"window": tok}).get_json()["already"] is True
    assert confirm(env, tok)["result"] == "cancelled"
    assert n_scans(env) == 0 and env.c.execute("SELECT count(*) AS n FROM bt_break").fetchone()["n"] == 0
    st = env.c.execute("SELECT status, count(*) AS n FROM bt_scan_pending GROUP BY 1").fetchall()
    assert st == [{"status": "cancelled", "n": 2}]


# ---------------------------------------------------------------- expiry
def test_window_expires_after_120s_from_its_oldest_scan(env):
    tok = add(env, env.ana)["window"]["token"]
    env.clock.add(seconds=100)
    j = add(env, env.luis, tok)
    assert j["window"]["expires_in_s"] == 20                                 # the oldest scan sets the deadline
    env.clock.add(seconds=19)
    assert env.app.test_client().get(f"/api/scan/window?window={tok}", headers=H, environ_base=KIOSK).get_json()["result"] == "open"
    env.clock.add(seconds=1)                                                 # 120 s after Ana's scan
    r = confirm(env, tok)
    assert r == {"result": "expired"}
    assert confirm(env, tok)["result"] == "expired" and n_scans(env) == 0
    # a scan after the expiry opens a new window and says the old one was dropped
    j = add(env, env.ana, tok)
    assert j["result"] == "added" and j["previous"] == "expired" and j["window"]["token"] != tok


def test_expiry_sweep_marks_abandoned_windows(env):
    tok = add(env, env.ana)["window"]["token"]
    assert svc.window_expire_due(env.c, T0 + timedelta(seconds=119), 120) == 0
    assert svc.window_expire_due(env.c, T0 + timedelta(seconds=121), 120) == 1
    assert svc.window_expire_due(env.c, T0 + timedelta(seconds=200), 120) == 0
    assert env.c.execute("SELECT outcome FROM bt_scan_window WHERE token=%s", (tok,)).fetchone()["outcome"] == "expired"
    assert env.c.execute("SELECT status FROM bt_scan_pending").fetchone()["status"] == "expired"


def test_window_seconds_is_configurable(env):
    cfg = copy.deepcopy(env.cfg)
    cfg["web"]["confirm_window_seconds"] = 45
    app = create_app(cfg, now_fn=env.clock)
    j = add(env, env.ana, app=app)
    assert j["window"]["expires_in_s"] == 45 and j["window"]["window_s"] == 45


# ---------------------------------------------------------------- rules at scan time and at confirm
def test_third_break_blocked_at_scan_not_added(env):
    take_break(env, env.ana, T0 - timedelta(hours=3), 9)
    take_break(env, env.ana, T0 - timedelta(hours=1), 10)
    tok = add(env, env.luis)["window"]["token"]
    j = add(env, env.ana, tok)
    assert j["result"] == "blocked" and j["breaks_taken"] == 2 and len(j["window"]["rows"]) == 1   # Luis only
    assert env.c.execute("SELECT kind, method FROM bt_event").fetchall() == [{"kind": "blocked_extra_break", "method": "scan"}]
    j = add(env, env.ana)                                                    # without a window: no window is opened
    assert j["result"] == "blocked" and j["window"] is None
    m = env.app.test_client().get("/metrics").data.decode()
    assert 'breaktracker_blocked_extra_break_total{method="scan"} 2.0' in m


def test_second_break_warning_shown_in_the_row(env):
    take_break(env, env.ana, T0 - timedelta(hours=2), 12.5)
    row = add(env, env.ana)["window"]["rows"][0]
    assert row["break_no"] == 2 and row["first_break_alert"] == {"duration_s": 750, "over_s": 150}


def test_revalidated_at_confirm(env):
    """State changes between scan and Yes: a lead's manual entry, or the other screen confirming first."""
    rules = env.app.extensions["bt_rules"]
    tok = add(env, env.ana)["window"]["token"]                               # Ana planned OUT at 6:00:00
    add(env, env.luis, tok)                                                  # Luis planned OUT
    env.clock.add(seconds=10)
    svc.record(env.c, rules, env.ana, env.clock(), "manual", entered_by=env.lead, expect="out")   # lead sent her meanwhile
    env.clock.add(seconds=10)
    r = confirm(env, tok)
    by = {x["name"]: x for x in r["results"]}
    assert by["Ana Ramos (test)"]["result"] == "skipped" and by["Ana Ramos (test)"]["reason"] == \
        "changed since the scan (entry at 6:00 PM)"
    assert by["Luis Diaz (test)"]["result"] == "out" and (r["recorded"], r["skipped"]) == (1, 1)
    assert env.c.execute("SELECT count(*) AS n FROM bt_scan WHERE associate_id=%s", (env.ana,)).fetchone()["n"] == 1


def test_two_screens_cannot_double_record(env):
    t1 = add(env, env.ana)["window"]["token"]                                # screen 1
    env.clock.add(seconds=4)
    t2 = add(env, env.ana)["window"]["token"]                                # screen 2 (its own window)
    assert t1 != t2
    assert confirm(env, t2)["results"][0]["result"] == "out"                # screen 2 first: start = its scan
    r = confirm(env, t1)["results"][0]
    assert r["result"] == "skipped" and r["reason"].startswith("changed since the scan")
    assert n_scans(env) == 1 and env.c.execute("SELECT start_ts FROM bt_break").fetchone()["start_ts"] == T0 + timedelta(seconds=4)


def test_double_confirm_is_idempotent(env):
    tok = add(env, env.ana)["window"]["token"]
    add(env, env.luis, tok)
    first = confirm(env, tok)
    env.clock.add(seconds=1)
    again = confirm(env, tok)
    assert again["repeat"] is True and again["results"] == first["results"] and again["recorded"] == 2
    assert n_scans(env) == 2
    assert wpost(env, "/api/scan/window/cancel", {"window": tok}).get_json() == {"result": "confirmed", "already": True}
    # concurrent presses (two threads): still one recording per person
    tok = add(env, svc.add_associate(env.c, "Con", "Current (test)"))["window"]["token"]
    out = []
    th = [threading.Thread(target=lambda: out.append(confirm(env, tok))) for _ in range(4)]
    [t.start() for t in th]; [t.join() for t in th]
    assert sorted(o["repeat"] for o in out) == [False, True, True, True]
    assert n_scans(env) == 3
    m = env.app.test_client().get("/metrics").data.decode()
    assert 'breaktracker_scan_windows_total{outcome="confirmed"} 2.0' in m
    assert 'breaktracker_scan_window_rows_total{result="recorded"} 3.0' in m
    assert "breaktracker_scan_confirm_seconds_count 3.0" in m


def test_unknown_and_deactivated_badges(env):
    r = wpost(env, "/api/scan/window/add", {"code": "BTAAAAAAAAAAAAAAAA"}).get_json()
    assert r == {"result": "unknown"}
    assert wpost(env, "/api/scan/window/add", {"code": "hello"}).get_json() == {"result": "unknown"}
    svc.set_active(env.c, env.luis, False)
    assert add(env, env.luis)["result"] == "inactive"
    assert env.c.execute("SELECT count(*) AS n FROM bt_scan_window").fetchone()["n"] == 0
    assert wpost(env, "/api/scan/window/confirm", {"window": "nope"}).get_json() == {"result": "unknown_window"}
    assert env.app.test_client().post("/api/scan/window/add", json={"code": "x"}, environ_base=KIOSK).status_code == 403  # no X-BT
    assert env.app.test_client().post("/api/scan/window/add", json={"code": "x"}, headers=H,
                                      environ_base={"REMOTE_ADDR": "8.8.8.8"}).status_code == 403


def test_max_20_rows(env):
    ids = mk(env, 21, "Max (test)")
    tok = None
    for aid in ids[:20]:
        tok = add(env, aid, tok)["window"]["token"]
    j = add(env, ids[20], tok)
    assert j["result"] == "full" and len(j["window"]["rows"]) == 20


# ---------------------------------------------------------------- switch + compatibility
def test_switch_off_is_the_old_instant_scan(env):
    cfg = copy.deepcopy(env.cfg)
    cfg["web"]["scan_confirm"] = False
    app = create_app(cfg, now_fn=env.clock)
    page = app.test_client().get("/", environ_base=KIOSK).data.decode()
    assert 'data-scan-confirm="0"' in page
    r = app.test_client().post("/api/scan/window/add", json={"code": env.token(env.ana)}, headers=H, environ_base=KIOSK)
    assert r.status_code == 409 and r.get_json() == {"error": "disabled"}
    j = app.test_client().post("/api/scan", json={"code": env.token(env.ana)}, headers=H, environ_base=KIOSK).get_json()
    assert j["result"] == "out" and n_scans(env) == 1
    assert app.test_client().get("/api/scan/onbreak", headers=H, environ_base=KIOSK).get_json()["scan_confirm"] is False


def test_switch_on_by_default_and_old_pages_keep_working(env):
    assert 'data-scan-confirm="1"' in env.app.test_client().get("/", environ_base=KIOSK).data.decode()
    j = env.app.test_client().get("/api/scan/onbreak", headers=H, environ_base=KIOSK).get_json()
    assert j["scan_confirm"] is True and j["build"] == __import__("breaktracker.web.app", fromlist=["PAGE_BUILD"]).PAGE_BUILD
    assert scan(env, env.token(env.ana)).get_json()["result"] == "out"        # a page loaded before B16 (instant API)


def test_lead_session_unchanged_with_confirm_on(env):
    from test_batch import batch, session
    s = session(env)
    j = batch(env, s, "out", [env.ana]).get_json()
    assert j["recorded"] == 1
    assert env.c.execute("SELECT method, entered_by, confirmed_at FROM bt_scan").fetchone() == \
        {"method": "manual", "entered_by": env.lead, "confirmed_at": None}


# ---------------------------------------------------------------- pilot report, migration
def test_pilot_report_counts_windows(env):
    t = add(env, env.ana)["window"]["token"]; add(env, env.luis, t)
    env.clock.add(seconds=30); confirm(env, t)                               # confirmed, 2 rows, 30 s each
    env.clock.add(minutes=5)
    t = add(env, env.ana)["window"]["token"]; wpost(env, "/api/scan/window/cancel", {"window": t})   # cancelled
    t = add(env, env.ana)["window"]["token"]; add(env, env.luis, t)
    rid = env.app.test_client().get(f"/api/scan/window?window={t}", headers=H, environ_base=KIOSK).get_json()["window"]["rows"][1]["row"]
    wpost(env, "/api/scan/window/remove", {"window": t, "row": rid})          # ✕
    env.clock.add(minutes=3)
    svc.window_expire_due(env.c, env.clock(), 120)                           # expired
    r = svc.pilot_report(env.c, env.app.extensions["bt_rules"], T0.date(), env.clock())
    assert r["windows"] == {"confirmed": 1, "cancelled": 1, "expired": 1, "open": 0}
    assert r["window_rows"]["removed"] == 1 and r["window_rows"]["recorded"] == 2 and r["scans_not_confirmed"] == 2
    assert r["avg_confirm_s"] == 30.0
    txt = svc.format_pilot_report(r)
    assert "scan windows: confirmed 1, cancelled 1, expired 1" in txt and "removed with x: 1" in txt and "avg 30.0 s" in txt
    cl, _, _ = login(env)
    page = cl.get(f"/admin/pilot?date={T0.date()}").data.decode()
    assert "Scan confirmation windows" in page and "scans not confirmed 2" in page


def test_migration_006_on_v5_database_with_data(env):
    owner = env.dsn[0]
    with psycopg.connect(owner, autocommit=True) as c:
        c.execute("DROP TABLE bt_scan_pending, bt_scan_window")
        c.execute("ALTER TABLE bt_scan DROP COLUMN confirmed_at")
        c.execute("UPDATE bt_meta SET value='5' WHERE key='schema_version'")
    take_break(env, env.ana, T0 - timedelta(hours=1), 8)
    Store(owner).apply_schema()
    Store(owner).apply_schema()                                              # idempotent
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT value FROM bt_meta WHERE key='schema_version'").fetchone()[0] == "6"
        assert c.execute("SELECT count(*), count(confirmed_at) FROM bt_scan").fetchone() == (2, 0)
        assert c.execute("SELECT duration_s FROM bt_break").fetchone() == (480,)
    assert "006_scan_confirm.sql" in [p.name for p in SQL_DIR.glob("*.sql")]


def test_purge_removes_old_windows(env):
    add(env, env.ana)
    Store(env.dsn[0]).purge(90, T0 + timedelta(days=91))
    assert env.c.execute("SELECT count(*) AS n FROM bt_scan_pending").fetchone()["n"] == 0


# ---------------------------------------------------------------- the real page in headless Chromium + screenshots
def _browser():
    from test_live_view import _chromium
    if _chromium() is None:
        pytest.skip("no cached headless Chromium / playwright")
    return _chromium()


def _serve(app):
    from werkzeug.serving import make_server
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _wait(pg, sel, timeout=5):
    pg.wait_for_selector(sel, timeout=timeout * 1000)


def _scan(pg, code):
    pg.keyboard.type(code)
    pg.keyboard.press("Enter")


def test_confirm_window_in_the_browser_with_screenshots(env):
    exe = _browser()
    from playwright.sync_api import sync_playwright
    rules = env.app.extensions["bt_rules"]
    names = [("Maria", "Gonzalez"), ("Jean-Baptiste", "Okonkwo"), ("Siobhan", "O'Sullivan"), ("Kim", "Le"), ("Carlos", "Vega")]
    ids = [svc.add_associate(env.c, f, l) for f, l in names]
    take_break(env, ids[2], T0 - timedelta(hours=3), 12.5)                  # Siobhan: 1st break was 12:30
    svc.record(env.c, rules, ids[3], T0 - timedelta(minutes=12, seconds=10), "scan")   # Kim on break 12:10 -> over by 2:10
    svc.record(env.c, rules, ids[4], T0 - timedelta(minutes=9, seconds=40), "scan")    # Carlos 9:40 away
    svc.record(env.c, rules, env.luis, T0 - timedelta(minutes=3), "scan")              # someone else in the room
    srv = _serve(env.app)
    SHOTS.mkdir(exist_ok=True)
    try:
        with sync_playwright() as p:
            br = p.chromium.launch(executable_path=exe)
            pg = br.new_page(viewport={"width": 1600, "height": 900})
            pg.goto(f"http://127.0.0.1:{srv.server_port}/")
            _wait(pg, "#people li")
            # 1 badge
            _scan(pg, env.token(ids[0]))
            _wait(pg, "#confirm:not(.hidden) .cw-row")
            assert pg.inner_text("#cw-title") == "Send to break (1)" and pg.inner_text("#cw-yes") == "Yes, send (1)"
            assert "BREAK · 1st break" in pg.inner_text("#cw-rows") and "Maria Gonzalez" in pg.inner_text("#cw-rows")
            assert pg.evaluate("document.activeElement.id") == "scan"                    # scanner keeps the focus
            _t.sleep(1.3)
            pg.screenshot(path=str(SHOTS / "41-confirm-1-row.png"))
            # 4 more badges (mixed): 2 to break, 2 back
            for aid in ids[1:]:
                _scan(pg, env.token(aid))
                _t.sleep(0.25)
            for _ in range(50):
                if pg.locator("#cw-rows .cw-row").count() == 5:
                    break
                _t.sleep(0.1)
            assert pg.locator("#cw-rows .cw-row").count() == 5
            assert pg.inner_text("#cw-title") == "Confirm: 3 to break, 2 back" == pg.inner_text("#cw-yes")
            rows = pg.inner_text("#cw-rows")
            assert "BACK TO WORK · 12:10 away" in rows and "over by 2:10" in rows and "9:40 away" in rows
            assert "⚠ 1st break was 12:30" in rows and "2nd break" in rows
            _scan(pg, env.token(ids[0]))                                                 # duplicate
            _t.sleep(0.5)
            assert "already in the list" in pg.inner_text("#cw-msg") and pg.locator("#cw-rows .cw-row").count() == 5
            _t.sleep(1.3)
            pg.screenshot(path=str(SHOTS / "42-confirm-5-rows-mixed.png"))
            assert n_scans(env) == 5                                                     # still only the setup rows
            pg.click("#cw-yes")
            _wait(pg, "#cw-summary:not(.hidden)")
            summ = pg.inner_text("#cw-sum-list")
            assert pg.inner_text("#cw-sum-title") == "Recorded: 5"
            assert "ON BREAK · 1st break · out at 6:00 PM" in summ and "BACK TO WORK · 12:10" in summ and "over by 2:10" in summ
            _t.sleep(1.3)
            pg.screenshot(path=str(SHOTS / "43-confirm-result-summary.png"))
            pg.click("#cw-sum-ok")
            assert pg.is_hidden("#confirm")
            # cancel
            env.clock.add(minutes=1)
            _scan(pg, env.token(env.ana))
            _wait(pg, "#confirm:not(.hidden) .cw-row")
            pg.click("#cw-cancel")
            _wait(pg, "#cw-closed:not(.hidden)")
            assert pg.inner_text("#cw-closed-title") == "CANCELLED" and "Nothing was recorded" in pg.inner_text("#cw-closed-text")
            _t.sleep(1.3)
            pg.screenshot(path=str(SHOTS / "44-confirm-cancelled.png"))
            # expiry: the server clock jumps past the deadline; the page asks the server and shows TIME RAN OUT
            _t.sleep(4.5)
            _scan(pg, env.token(env.ana))
            _wait(pg, "#confirm:not(.hidden) .cw-row")
            _scan(pg, env.token(ids[0]))
            for _ in range(30):
                if pg.locator("#cw-rows .cw-row").count() == 2:
                    break
                _t.sleep(0.1)
            env.clock.add(seconds=121)
            pg.click("#cw-yes")                                                          # too late: expired
            _wait(pg, "#cw-closed:not(.hidden)")
            assert pg.inner_text("#cw-closed-title") == "TIME RAN OUT"
            _t.sleep(1.3)
            pg.screenshot(path=str(SHOTS / "45-confirm-expired.png"))
            br.close()
    finally:
        srv.shutdown()
    assert n_scans(env) == 5 + 5
    assert env.c.execute("SELECT count(*) AS n FROM bt_scan WHERE confirmed_at IS NOT NULL").fetchone()["n"] == 5
    assert env.c.execute("SELECT outcome FROM bt_scan_window ORDER BY id").fetchall() == \
        [{"outcome": "confirmed"}, {"outcome": "cancelled"}, {"outcome": "expired"}]


def test_switch_off_page_scans_instantly_in_the_browser(env):
    exe = _browser()
    from playwright.sync_api import sync_playwright
    cfg = copy.deepcopy(env.cfg)
    cfg["web"]["scan_confirm"] = False
    srv = _serve(create_app(cfg, now_fn=env.clock))
    try:
        with sync_playwright() as p:
            br = p.chromium.launch(executable_path=exe)
            pg = br.new_page(viewport={"width": 1600, "height": 900})
            pg.goto(f"http://127.0.0.1:{srv.server_port}/")
            _t.sleep(0.5)
            _scan(pg, env.token(env.ana))
            _wait(pg, "#result:not(.hidden)")
            assert pg.inner_text("#r-state") == "ON BREAK" and pg.is_hidden("#confirm")
            br.close()
    finally:
        srv.shutdown()
    assert n_scans(env) == 1
