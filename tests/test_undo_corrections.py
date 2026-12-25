"""B15: undo in the lead session, admin corrections (audited), pilot report."""
import io
import json
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

from breaktracker.web import service as svc
from test_batch import batch, session, sget, spost
from test_web import T0, env, kpost, login, scan  # noqa: F401


def undo(e, s, ids):
    return spost(e, "/api/kiosk/undo", {"undo_ids": ids}, s).get_json()


def nscan(e, aid=None):
    if aid is None:
        return e.c.execute("SELECT count(*) AS n FROM bt_scan").fetchone()["n"]
    return e.c.execute("SELECT count(*) AS n FROM bt_scan WHERE associate_id=%s", (aid,)).fetchone()["n"]


def test_undo_single_out(env):
    s = session(env)
    r = batch(env, s, "out", [env.ana]).get_json()["results"][0]
    assert r["result"] == "out" and r["undo_id"]
    j = undo(env, s, [r["undo_id"]])
    assert j["results"][0]["result"] == "undone" and j["undone"] == 1
    assert nscan(env) == 0 and env.c.execute("SELECT count(*) AS n FROM bt_break").fetchone()["n"] == 0
    a = env.c.execute("SELECT action, actor_id, associate_id, old FROM bt_audit").fetchone()
    assert (a["action"], a["actor_id"], a["associate_id"]) == ("undo", env.lead, env.ana)
    assert a["old"]["scan"]["method"] == "manual" and a["old"]["created_break"]["status"] == "open"
    # undone = as if never: the person can go out right away (no debounce), and it doesn't use a break
    assert scan(env, env.token(env.ana)).get_json()["break_no"] == 1
    assert undo(env, s, [r["undo_id"]])["results"][0]["reason"] == "already undone"
    m = env.app.test_client().get("/metrics").data.decode()
    assert 'breaktracker_undo_total{result="undone"} 1.0' in m


def test_undo_back_to_work_restores_the_break_exactly(env):
    scan(env, env.token(env.ana))                                   # out by badge at T0
    before = env.c.execute("SELECT * FROM bt_break").fetchone()
    env.clock.add(minutes=4)
    s = session(env)
    r = batch(env, s, "in", [env.ana]).get_json()["results"][0]    # mistaken back to work
    assert r["result"] == "in"
    assert undo(env, s, [r["undo_id"]])["undone"] == 1
    after = env.c.execute("SELECT * FROM bt_break").fetchone()
    assert after == before                                          # same id, start, open, no end
    assert nscan(env) == 1
    env.clock.add(minutes=5)
    back = scan(env, env.token(env.ana)).get_json()
    assert (back["result"], back["this_s"]) == ("in", 540)          # the real return closes the original break


def test_undo_all_of_a_batch_and_limit_not_used(env):
    rules = env.app.extensions["bt_rules"]
    svc.record(env.c, rules, env.ana, T0 - timedelta(hours=2), "scan")
    svc.record(env.c, rules, env.ana, T0 - timedelta(hours=2) + timedelta(minutes=8), "scan")   # 1 break used
    zoe = svc.add_associate(env.c, "Zoe", "Alvarez")
    s = session(env)
    res = batch(env, s, "out", [env.ana, env.luis, zoe]).get_json()["results"]
    j = undo(env, s, [r["undo_id"] for r in res][::-1])
    assert j["undone"] == 3 and j["refused"] == 0
    assert env.c.execute("SELECT count(*) AS n FROM bt_break WHERE start_ts = %s", (T0,)).fetchone()["n"] == 0
    env.clock.add(minutes=1)
    o = batch(env, s, "out", [env.ana]).get_json()["results"][0]
    assert (o["result"], o["break_no"]) == ("out", 2)              # the undone break did not count


def test_undo_refused_after_a_newer_scan(env):
    s = session(env)
    r = batch(env, s, "out", [env.ana]).get_json()["results"][0]
    env.clock.add(seconds=40)
    assert scan(env, env.token(env.ana)).get_json()["result"] == "in"          # the person scanned back
    j = undo(env, s, [r["undo_id"]])
    assert j["results"][0]["result"] == "refused" and j["results"][0]["reason"].startswith("newer scan at ")
    assert nscan(env) == 2 and env.c.execute("SELECT count(*) AS n FROM bt_audit").fetchone()["n"] == 0


def test_undo_only_inside_the_same_session(env):
    s1 = session(env)
    r = batch(env, s1, "out", [env.ana]).get_json()["results"][0]
    s2 = session(env)
    assert undo(env, s2, [r["undo_id"]])["results"][0]["reason"] == "not an action of this session"
    spost(env, "/api/kiosk/session/end", {}, s1)
    assert spost(env, "/api/kiosk/undo", {"undo_ids": [r["undo_id"]]}, s1).status_code == 401   # session ended


def test_undo_add_associate(env):
    s = session(env)
    j = spost(env, "/api/kiosk/associate", {"first_name": "Wrong", "last_name": "Name"}, s).get_json()
    assert j["undo_id"]
    assert undo(env, s, [j["undo_id"]])["undone"] == 1
    assert env.c.execute("SELECT count(*) AS n FROM bt_associate WHERE last_name='Name'").fetchone()["n"] == 0
    a = env.c.execute("SELECT action, old FROM bt_audit").fetchone()
    assert a["action"] == "undo_add_associate" and "badge_token" not in a["old"]


def test_supervisor_page_undo(env):
    cl, tok, _ = login(env, "lead", "lead password 123")
    r = cl.post("/api/batch", json={"action": "out", "associate_ids": [env.ana]}, headers={"X-CSRF": tok}).get_json()["results"][0]
    j = cl.post("/api/undo", json={"undo_ids": [r["undo_id"]]}, headers={"X-CSRF": tok}).get_json()
    assert j["undone"] == 1 and nscan(env) == 0
    r = cl.post("/api/batch", json={"action": "out", "associate_ids": [env.ana]}, headers={"X-CSRF": tok}).get_json()["results"][0]
    env.clock.add(minutes=11)
    assert cl.post("/api/undo", json={"undo_ids": [r["undo_id"]]}, headers={"X-CSRF": tok}).get_json()["refused"] == 1


# ---------------------------------------------------------------- admin corrections
def admin_post(e, cl, tok, bid, what, **form):
    return cl.post(f"/admin/corrections/{bid}/{what}", data={"csrf": tok, "date": "2026-11-20", "aid": str(e.ana), **form})


def test_admin_delete_edit_close_with_audit(env):
    rules = env.app.extensions["bt_rules"]
    svc.record(env.c, rules, env.ana, T0, "scan"); svc.record(env.c, rules, env.ana, T0 + timedelta(minutes=12), "scan")
    svc.record(env.c, rules, env.ana, T0 + timedelta(hours=1), "scan")                               # open
    b1, b2 = [r["id"] for r in env.c.execute("SELECT id FROM bt_break ORDER BY start_ts").fetchall()]
    env.clock.t = T0 + timedelta(hours=1, minutes=20)
    cl, tok, _ = login(env)
    # edit: end before start refused; overlap refused; other workday refused; missing reason refused
    for form, err in (({"start": "2026-11-20T18:10", "end": "2026-11-20T18:05", "reason": "typo"}, "end must be after"),
                      ({"start": "2026-11-20T18:00", "end": "2026-11-20T19:05", "reason": "typo"}, "overlap"),
                      ({"start": "2026-11-21T18:00", "end": "2026-11-21T18:09", "reason": "typo"}, "within the workday"),
                      ({"start": "2026-11-20T18:00", "end": "2026-11-20T18:09", "reason": ""}, "reason is required")):
        r = admin_post(env, cl, tok, b1, "edit", **form)
        assert err in cl.get(r.headers["Location"]).data.decode(), err
    assert admin_post(env, cl, tok, b1, "edit", start="2026-11-20T18:00", end="2026-11-20T18:09", reason="badge scanned late").status_code == 302
    row = env.c.execute("SELECT duration_s, end_ts FROM bt_break WHERE id=%s", (b1,)).fetchone()
    assert row["duration_s"] == 540 and env.c.execute("SELECT count(*) AS n FROM bt_scan WHERE ts=%s", (row["end_ts"],)).fetchone()["n"] == 1
    # close the open break at 19:08 ET
    admin_post(env, cl, tok, b2, "close", end="2026-11-20T19:08", reason="forgot to scan back")
    assert env.c.execute("SELECT status, duration_s, in_method FROM bt_break WHERE id=%s", (b2,)).fetchone() == \
        {"status": "completed", "duration_s": 480, "in_method": "manual"}
    # delete
    admin_post(env, cl, tok, b1, "delete", reason="entered by mistake")
    assert env.c.execute("SELECT count(*) AS n FROM bt_break WHERE id=%s", (b1,)).fetchone()["n"] == 0
    acts = [(a["action"], a["reason"]) for a in env.c.execute("SELECT action, reason FROM bt_audit ORDER BY id").fetchall()]
    assert acts == [("edit_break", "badge scanned late"), ("close_break", "forgot to scan back"), ("delete_break", "entered by mistake")]
    page = cl.get(f"/admin/corrections?date=2026-11-20&aid={env.ana}").data.decode()
    assert "entered by mistake" in page and "forgot to scan back" in page and "Break 1" in page
    # reports reflect it: one break left (the closed one, now break 1)
    p = svc.person_shift_stats(env.c, rules, T0.date(), None, env.clock.t)[0]
    assert (p["breaks"], p["break_list"]) == (1, ["8.0"])
    # supervisors cannot use corrections
    lc, ltok, _ = login(env, "lead", "lead password 123")
    assert lc.get("/admin/corrections").status_code == 403
    assert lc.post(f"/admin/corrections/{b2}/delete", data={"csrf": ltok, "reason": "x" * 5}).status_code == 403


# ---------------------------------------------------------------- pilot report
def test_pilot_report_on_a_seeded_day(env, tmp_path, monkeypatch):
    rules = env.app.extensions["bt_rules"]
    R = lambda aid, t, m="scan", by=None: svc.record(env.c, rules, aid, t, m, entered_by=by)  # noqa: E731
    boss = env.c.execute("SELECT id FROM bt_user WHERE username='boss'").fetchone()["id"]
    zoe = svc.add_associate(env.c, "Zoe", "Alvarez")
    # Ana: 12 + 9 (1st > 11 -> 2nd-break warning), then a blocked 3rd
    R(env.ana, T0); R(env.ana, T0 + timedelta(minutes=12))
    R(env.ana, T0 + timedelta(hours=1)); R(env.ana, T0 + timedelta(hours=1, minutes=9))
    R(env.ana, T0 + timedelta(hours=2))
    # Luis: out by lead, in by boss 50 s later (two leads, < 1 min), then a no-return
    R(env.luis, T0, "manual", env.lead); R(env.luis, T0 + timedelta(seconds=50), "manual", boss)
    R(env.luis, T0 + timedelta(hours=1)); svc.expire_open(env.c, rules, T0 + timedelta(hours=2, minutes=1))
    # Zoe: open for 70 min, expiry not run
    R(zoe, T0 + timedelta(hours=3))
    # one undo by the lead and one admin correction
    env.clock.t = T0 + timedelta(hours=3, minutes=2)
    s = session(env)
    u = batch(env, s, "out", [svc.add_associate(env.c, "Temp", "Person")]).get_json()["results"][0]["undo_id"]
    spost(env, "/api/kiosk/undo", {"undo_ids": [u]}, s)
    b = env.c.execute("SELECT id FROM bt_break WHERE associate_id=%s ORDER BY start_ts LIMIT 1", (env.ana,)).fetchone()["id"]
    svc.admin_edit_break(env.c, rules, b, T0, T0 + timedelta(minutes=12), boss, "same times, audit test", T0 + timedelta(hours=4))
    kiosk = kpost(env, "/api/kiosk/pin", {"pin": "246810"}).get_json()["session"]
    spost(env, "/api/kiosk/associate", {"first_name": "New", "last_name": "Kiosk"}, kiosk)
    now = T0 + timedelta(hours=4, minutes=15)
    r = svc.pilot_report(env.c, rules, T0.date(), now)
    assert r["breaks"] == 5                                    # Ana 2, Luis 2, Zoe 1 (the undone one is gone)
    assert (r["manual"], r["entries"]) == (2, 8) and r["manual_pct"] == 25.0
    assert r["manual_by_lead"] == [("lead", 1), ("boss", 1)] or sorted(r["manual_by_lead"]) == [("boss", 1), ("lead", 1)]
    assert r["undo_by_lead"] == [("lead", 1)] and r["corrections"] == 1
    assert r["blocked"] == 1 and r["blocked_people"] == [("Ana Ramos (test)", 1)]
    assert r["second_break_warnings"] == ["Ana Ramos (test)"]
    assert (r["breaks_over"], r["no_return"], r["open_stale"]) == (1, 1, ["Zoe Alvarez"])
    assert r["kiosk_added"] == [("New Kiosk", False)]
    assert r["anomalies"]["short_breaks"] == [("Luis Diaz (test)", 50)]
    assert r["anomalies"]["pairs_two_leads"] == [("Luis Diaz (test)", 50, "lead", "boss")]
    text = svc.format_pilot_report(r)
    assert "manual: 2 (25.0%)" in text and "New Kiosk (badge NOT printed)" in text
    env.clock.t = now
    cl, _, _ = login(env)
    page = cl.get("/admin/pilot?date=2026-11-20&days=2").data.decode()
    assert "Pilot report" in page and "Luis Diaz (test) 50 s (lead" in page and page.count("<h2>2026-11-") == 2
    # CLI prints the same
    from breaktracker.web import __main__ as cli
    cfgf = tmp_path / "c.toml"; cfgf.write_text(f'[store]\ndsn = "{env.dsn[0]}"\n')
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert cli.main(["-c", str(cfgf), "pilot-report", "--date", "2026-11-20", "--days", "1"]) == 0
    assert "== 2026-11-20 ==" in buf.getvalue() and "blocked 3rd-break attempts: 1" in buf.getvalue()


def test_edit_keeps_seconds_when_a_field_is_untouched(env):
    rules = env.app.extensions["bt_rules"]
    svc.record(env.c, rules, env.ana, T0 + timedelta(seconds=24), "scan")
    svc.record(env.c, rules, env.ana, T0 + timedelta(minutes=13, seconds=44), "scan")
    b = env.c.execute("SELECT id FROM bt_break").fetchone()["id"]
    env.clock.t = T0 + timedelta(hours=1)
    cl, tok, _ = login(env)
    page = cl.get(f"/admin/corrections?date=2026-11-20&aid={env.ana}").data.decode()
    assert 'value="2026-11-20T18:00:24"' in page and 'value="2026-11-20T18:13:44"' in page and 'step="1"' in page
    admin_post(env, cl, tok, b, "edit", start="2026-11-20T18:00:24", end="2026-11-20T18:10:44", reason="returned earlier")
    assert env.c.execute("SELECT duration_s FROM bt_break").fetchone()["duration_s"] == 620
