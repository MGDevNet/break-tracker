"""Lead session + batch out/in (IT 2026-11-20): one PIN, up to 3 min, several people at once."""
import logging
from datetime import timedelta

from itsdangerous import URLSafeTimedSerializer

from breaktracker.web import service as svc
from test_web import KIOSK, T0, env, kpost, login, scan  # noqa: F401

H = {"X-BT": "1"}


def session(e, pin="246810", ip="10.0.70.50"):
    r = kpost(e, "/api/kiosk/pin", {"pin": pin}, ip=ip)
    assert r.status_code == 200
    j = r.get_json()
    assert j["session_seconds"] == 180 and j["idle_seconds"] == 60 and "token" in j     # old token still issued
    return j["session"]


def spost(e, url, body, sess, ip="10.0.70.50"):
    return e.app.test_client().post(url, json=body, headers={**H, "X-Kiosk-Session": sess}, environ_base={"REMOTE_ADDR": ip})


def sget(e, url, sess):
    return e.app.test_client().get(url, headers={**H, "X-Kiosk-Session": sess}, environ_base=KIOSK)


def batch(e, sess, action, ids):
    return spost(e, "/api/kiosk/batch", {"action": action, "associate_ids": ids}, sess)


def people(e, n):
    return [e.ana, e.luis] + [svc.add_associate(e.c, f"Person{chr(65 + i)}", "Batch (test)") for i in range(n - 2)]


def test_batch_out_5_then_in_3_all_entered_by_the_lead(env):
    ids = people(env, 5)
    s = session(env)
    r = batch(env, s, "out", ids)
    assert r.status_code == 200
    j = r.get_json()
    assert (j["recorded"], j["skipped"]) == (5, 0)
    assert [x["result"] for x in j["results"]] == ["out"] * 5 and all(x["break_no"] == 1 for x in j["results"])
    env.clock.add(minutes=9, seconds=40)
    assert batch(env, s, "in", ids[:3]).status_code == 401              # that session has long expired
    s = session(env)                                                     # the lead types the PIN again
    j = batch(env, s, "in", ids[:3]).get_json()
    assert [(x["result"], x["this_s"], x["over_s"]) for x in j["results"]] == [("in", 580, 0)] * 3
    rows = env.c.execute("SELECT method, entered_by FROM bt_scan").fetchall()
    assert len(rows) == 8 and all(r == {"method": "manual", "entered_by": env.lead} for r in rows)
    assert env.c.execute("SELECT count(*) AS n FROM bt_break WHERE status='open'").fetchone()["n"] == 2
    quick = sget(env, "/api/kiosk/session/onbreak", s).get_json()
    assert sorted(q["id"] for q in quick) == sorted(ids[3:]) and all(q["break_no"] == 1 for q in quick)


def test_mixed_states_are_skipped_with_a_reason(env):
    ids = people(env, 4)
    scan(env, env.token(env.ana))                                   # Ana already on break
    env.clock.add(minutes=2)
    s = session(env)
    j = batch(env, s, "out", ids).get_json()
    by = {x["associate_id"]: x for x in j["results"]}
    assert by[env.ana]["result"] == "skipped" and by[env.ana]["reason"] == "already on break"
    assert [by[i]["result"] for i in ids[1:]] == ["out"] * 3 and j["recorded"] == 3
    env.clock.add(minutes=1)
    j = batch(env, s, "in", [env.ana, ids[1], svc.add_associate(env.c, "Never", "Out (test)")]).get_json()
    assert [x["result"] for x in j["results"]] == ["in", "in", "skipped"]
    assert j["results"][2]["reason"] == "not on break"


def test_max_20_per_action(env):
    ids = people(env, 21)
    s = session(env)
    r = batch(env, s, "out", ids)
    assert r.status_code == 400 and r.get_json() == {"error": "too_many", "max": 20}
    assert env.c.execute("SELECT count(*) AS n FROM bt_scan").fetchone()["n"] == 0
    assert batch(env, s, "out", ids[:20]).get_json()["recorded"] == 20
    assert batch(env, s, "out", []).status_code == 400 and batch(env, s, "sideways", ids[:2]).status_code == 400


def test_session_idle_cap_done_and_binding(env):
    s = session(env)
    env.clock.add(seconds=59)
    assert sget(env, "/api/kiosk/session", s).status_code == 200      # a status check does NOT count as activity
    env.clock.add(seconds=2)
    assert batch(env, s, "out", [env.ana]).status_code == 401         # 61 s idle
    s = session(env)
    for _ in range(3):                                                # active every 50 s ...
        env.clock.add(seconds=50)
        assert sget(env, "/api/kiosk/search?q=an", s).status_code == 200
    env.clock.add(seconds=31)                                         # ... but 181 s after the PIN: cap
    assert sget(env, "/api/kiosk/search?q=an", s).status_code == 401
    s = session(env)
    assert spost(env, "/api/kiosk/session/end", {}, s).status_code == 200
    assert batch(env, s, "out", [env.ana]).status_code == 401         # Done ends it
    # bound to the PIN user: a re-signed token with another uid is refused
    s = session(env)
    data = URLSafeTimedSerializer("s" * 40, salt="lead-session").loads(s)
    forged = URLSafeTimedSerializer("s" * 40, salt="lead-session").dumps({**data, "uid": data["uid"] + 1})
    assert batch(env, forged, "out", [env.ana]).status_code == 401
    assert batch(env, "garbage", "out", [env.ana]).status_code == 401
    assert spost(env, "/api/kiosk/batch", {"action": "out", "associate_ids": [env.ana]}, s, ip="192.168.1.5").status_code == 403


def test_pin_lockout_still_applies(env):
    for _ in range(4):
        assert kpost(env, "/api/kiosk/pin", {"pin": "000000"}).status_code == 403
    assert kpost(env, "/api/kiosk/pin", {"pin": "000000"}).status_code == 423
    assert kpost(env, "/api/kiosk/pin", {"pin": "246810"}).status_code == 423


def test_debounce_inside_batches_and_duplicates(env):
    s = session(env)
    j = batch(env, s, "out", [env.ana, env.ana, env.luis]).get_json()
    assert [x["result"] for x in j["results"]] == ["out", "out"]      # duplicate id counted once
    env.clock.add(seconds=10)
    j = batch(env, s, "in", [env.ana]).get_json()
    assert j["results"][0]["result"] == "debounced" and j["results"][0]["reason"] == "recorded 10 s ago"


def test_third_break_in_a_batch_is_blocked_and_not_recorded(env):
    rules = env.app.extensions["bt_rules"]
    for k in (0, 1):
        svc.record(env.c, rules, env.ana, T0 + timedelta(minutes=20 * k), "scan")
        svc.record(env.c, rules, env.ana, T0 + timedelta(minutes=20 * k + 5), "scan")
    env.clock.t = T0 + timedelta(hours=1)
    s = session(env)
    j = batch(env, s, "out", [env.ana, env.luis]).get_json()
    a, l = j["results"]
    assert (a["result"], a["blocked"], a["reason"]) == ("skipped", True, "no breaks left (2 taken)")   # B15: blocked
    assert (l["result"], l["break_no"], l["extra_break"]) == ("out", 1, False)
    assert env.c.execute("SELECT count(*) AS n FROM bt_break WHERE associate_id=%s", (env.ana,)).fetchone()["n"] == 2


def test_add_associates_in_the_same_session_and_search_details(env):
    s = session(env)
    for first in ("Nina", "Omar"):
        r = spost(env, "/api/kiosk/associate", {"first_name": first, "last_name": "Newhire"}, s)
        assert r.status_code == 200 and "token" not in r.get_json()
    ids = [x["id"] for x in sget(env, "/api/kiosk/search?q=newhire", s).get_json()]
    assert len(ids) == 2
    batch(env, s, "out", ids)
    env.clock.add(minutes=6, seconds=12)
    s = session(env)
    found = sget(env, "/api/kiosk/search?q=nina", s).get_json()[0]
    assert found["on_break"] and found["break_no"] == 1 and found["start"] == T0.isoformat()
    assert found["start"] is not None
    rows = env.c.execute("SELECT created_by, created_via FROM bt_associate WHERE last_name='Newhire'").fetchall()
    assert rows == [{"created_by": env.lead, "created_via": "kiosk"}] * 2


def test_old_single_action_api_still_works(env):
    tok = kpost(env, "/api/kiosk/pin", {"pin": "246810"}).get_json()["token"]
    cl = env.app.test_client()
    found = cl.get("/api/kiosk/search?q=ana", headers={**H, "X-Manual-Token": tok}, environ_base=KIOSK).get_json()
    assert found[0]["id"] == env.ana and found[0]["on_break"] is False
    r = kpost(env, "/api/kiosk/manual", {"associate_id": env.ana, "expect": "out"}, tok).get_json()
    assert r["result"] == "out" and r["method"] == "manual"
    assert kpost(env, "/api/kiosk/manual", {"associate_id": env.luis, "expect": "out"}, tok).status_code == 401
    tok2 = kpost(env, "/api/kiosk/pin", {"pin": "246810"}).get_json()["token"]
    r = kpost(env, "/api/kiosk/associate", {"first_name": "Old", "last_name": "Flow"}, tok2).get_json()
    assert r["result"] == "created" and "token" in r


def test_supervisor_page_batch_and_metrics_and_log(env, caplog):
    cl, tok, _ = login(env, "lead", "lead password 123")
    assert cl.post("/api/batch", json={"action": "out", "associate_ids": [env.ana, env.luis]}).status_code == 400  # CSRF
    with caplog.at_level(logging.INFO, logger="breaktracker"):
        j = cl.post("/api/batch", json={"action": "out", "associate_ids": [env.ana, env.luis]}, headers={"X-CSRF": tok}).get_json()
    assert j["recorded"] == 2
    line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("batch:")]
    assert line == ["batch: user=lead action=out people=2 recorded=2 skipped=0"]
    assert "Ana" not in line[0]
    quick = cl.get("/api/sup/onbreak").get_json()
    assert sorted(q["id"] for q in quick) == sorted([env.ana, env.luis])
    rows = env.c.execute("SELECT entered_by FROM bt_scan").fetchall()
    assert rows == [{"entered_by": env.lead}] * 2
    m = env.app.test_client().get("/metrics").data.decode()
    assert 'breaktracker_batch_size_count{action="out"} 1.0' in m and 'breaktracker_batch_size_sum{action="out"} 2.0' in m
    assert cl.get("/sup").status_code == 200


def test_lead_session_in_the_browser(env):
    """Real page: PIN once, pick 2 people on break from the quick list + 1 working by search, two batches, Done."""
    import threading
    import time as _t

    import pytest
    from test_live_view import _chromium
    if _chromium() is None:
        pytest.skip("no cached headless Chromium / playwright")
    from playwright.sync_api import sync_playwright
    from werkzeug.serving import make_server
    rules = env.app.extensions["bt_rules"]
    zoe = svc.add_associate(env.c, "Zoe", "Alvarez")
    svc.record(env.c, rules, env.ana, T0 - timedelta(minutes=12), "scan")
    svc.record(env.c, rules, env.luis, T0 - timedelta(minutes=5), "scan")
    srv = make_server("127.0.0.1", 0, env.app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as p:
            br = p.chromium.launch(executable_path=_chromium())
            k = br.new_page(viewport={"width": 1600, "height": 1000})
            k.goto(f"http://127.0.0.1:{srv.server_port}/")
            k.click("#cantscan")
            for d in "246810":
                k.click(f"#pinpad button:text-is('{d}')")
            k.wait_for_selector("#m-session:not(.hidden)")
            k.wait_for_selector("#m-quick button")
            k.click("#m-quick button:has-text('Ana Ramos')"); k.click("#m-quick button:has-text('Luis Diaz')")
            k.fill("#mq", "zoe")
            k.wait_for_selector("#m-results button:has-text('Zoe Alvarez')"); k.click("#m-results button:has-text('Zoe Alvarez')")
            assert k.input_value("#mq") == ""                                          # search clears for the next name
            assert k.inner_text("#b-in") == "Back to work (2)" and k.inner_text("#b-out") == "Send to break (1)"
            assert "on break" in k.inner_text("#m-selected") and "1st break" in k.inner_text("#m-selected")
            k.click("#b-in"); k.wait_for_selector("#m-summary:not(.hidden)")
            summ = k.inner_text("#sum-list")
            assert "over by 2:00" in summ and "BACK TO WORK · 5:00" in summ
            k.click("#sum-ok"); _t.sleep(0.3)
            assert k.inner_text("#b-out") == "Send to break (1)" and k.inner_text("#b-in") == "Back to work (0)"
            k.click("#b-out"); k.wait_for_selector("#m-summary:not(.hidden)")
            assert "ON BREAK · 1st break" in k.inner_text("#sum-list")
            k.click("#sum-ok"); k.click("#m-done"); _t.sleep(0.3)
            assert k.is_hidden("#manual")
            br.close()
    finally:
        srv.shutdown()
    rows = env.c.execute("SELECT method, entered_by FROM bt_scan WHERE ts = %s", (T0,)).fetchall()
    assert len(rows) == 3 and all(r == {"method": "manual", "entered_by": env.lead} for r in rows)
    assert env.c.execute("SELECT status FROM bt_break WHERE associate_id=%s", (zoe,)).fetchone()["status"] == "open"
