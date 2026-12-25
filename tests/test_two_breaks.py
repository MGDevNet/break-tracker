"""Final rule (IT 2026-11-20): 2 SEPARATE breaks of 10 min per person per shift. No bank, no carry-over.
A break over 10 is over by (duration - 10); a 3rd+ break is over as a whole. The public page never shows time left."""
import csv
import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from breaktracker.web import service as svc
from test_live_view import STATIC, _chromium, live
from test_web import T0, env, login, scan  # noqa: F401


def brk(e, aid, start, minutes, method="scan"):
    rules = e.app.extensions["bt_rules"]
    by = e.lead if method == "manual" else None
    a = svc.record(e.c, rules, aid, start, method, entered_by=by)
    b = svc.record(e.c, rules, aid, start + timedelta(minutes=minutes), method, entered_by=by)
    return a, b


def stats(e, shift="afternoon", now=None):
    return {p["associate"]: p for p in
            svc.person_shift_stats(e.c, e.app.extensions["bt_rules"], T0.date(), shift, now or T0 + timedelta(hours=6))}


def test_6_plus_13_one_break_over_by_3_no_carry_over(env):
    o1, i1 = brk(env, env.ana, T0, 6)
    assert (o1["break_no"], i1["this_s"], i1["over_s"], i1["over_limit"]) == (1, 360, 0, False)
    o2, i2 = brk(env, env.ana, T0 + timedelta(hours=2), 13)
    assert (o2["break_no"], i2["this_s"], i2["over_s"], i2["over_limit"]) == (2, 780, 180, True)   # the 4 unused min don't help
    for k in ("used_s", "left_s", "used_before_s", "allowance_s"):
        assert k not in o2 and k not in i2
    p = stats(env)["Ana Ramos (test)"]
    assert (p["breaks"], p["break_list"], p["breaks_over"], p["minutes_over"], p["flags"]) == \
        (2, ["6.0", "13.0"], 1, 3.0, ["1 over 10"])


def test_9_plus_9_ok(env):
    brk(env, env.ana, T0, 9)
    _, i2 = brk(env, env.ana, T0 + timedelta(hours=2), 9)
    assert (i2["over_s"], i2["over_limit"]) == (0, False)
    p = stats(env)["Ana Ramos (test)"]
    assert (p["breaks_over"], p["excess_s"], p["flags"], p["flagged"]) == (0, 0, [], False)


def test_both_breaks_over(env):
    brk(env, env.ana, T0, 12)
    brk(env, env.ana, T0 + timedelta(hours=2), 11)
    p = stats(env)["Ana Ramos (test)"]
    assert (p["breaks_over"], p["minutes_over"], p["flags"]) == (2, 3.0, ["2 over 10", "1st break over 11"])


def test_third_break_is_blocked_now(env):
    """B15 replaced 'recorded and flagged' with 'refused, nothing recorded' (see test_block_and_alert.py)."""
    brk(env, env.ana, T0, 5)
    brk(env, env.ana, T0 + timedelta(hours=1), 5)
    r = svc.record(env.c, env.app.extensions["bt_rules"], env.ana, T0 + timedelta(hours=2), "scan")
    assert (r["result"], r["breaks_taken"]) == ("blocked", 2)
    p = stats(env)["Ana Ramos (test)"]
    assert (p["breaks"], p["extra_breaks"], p["blocked"]) == (2, 0, 1) and "1 blocked break attempt" in p["flags"]


def test_manual_entries_count_the_same(env):
    brk(env, env.ana, T0, 12, method="manual")
    _, i2 = brk(env, env.ana, T0 + timedelta(hours=1), 9)
    assert (i2["break_no"], i2["over_s"]) == (2, 0)
    p = stats(env)["Ana Ramos (test)"]
    assert (p["manual"], p["breaks_over"], p["minutes_over"]) == (2, 1, 2.0)


def test_break_stays_in_the_shift_where_it_started(env):
    start = datetime(2026, 11, 20, 19, 55, tzinfo=timezone.utc)          # 14:55 ET, morning ends 15:00
    _, i = brk(env, env.ana, start, 13)
    assert (i["break_no"], i["over_s"]) == (1, 180)
    assert env.c.execute("SELECT shift_name FROM bt_break").fetchone()["shift_name"] == "morning"
    o2, _ = brk(env, env.ana, start + timedelta(minutes=40), 5)          # afternoon, SAME workday: break 2 (B15)
    assert o2["break_no"] == 2


def test_running_break_counts_on_supervisor_side_and_metrics(env):
    rules = env.app.extensions["bt_rules"]
    brk(env, env.ana, T0, 9)
    svc.record(env.c, rules, env.ana, T0 + timedelta(hours=1), "scan")
    env.clock.t = T0 + timedelta(hours=1, minutes=12)
    j = live(env).get_json()
    assert j["people"][0]["break_no"] == 2 and set(j["people"][0]) == {"name", "start", "break_no", "first_over"}
    p = stats(env, now=env.clock.t)["Ana Ramos (test)"]
    assert p["open_now"] and p["break_list"] == ["9.0", "12.0 (running)"] and p["minutes_over"] == 2.0
    m = env.app.test_client().get("/metrics").data.decode()
    assert 'breaktracker_breaks_over_limit_current_shift{reader="DRY Break Room kiosk"} 1.0' in m
    assert 'breaktracker_people_over_limit_current_shift{reader="DRY Break Room kiosk"} 1.0' in m
    assert "allowance" not in m


def test_supervisor_page_and_csvs(env):
    brk(env, env.ana, T0, 9); brk(env, env.ana, T0 + timedelta(hours=2), 9)             # ok
    brk(env, env.luis, T0, 6); brk(env, env.luis, T0 + timedelta(hours=2), 13)          # 1 over, by 3
    env.clock.t = T0 + timedelta(hours=5)
    cl, _, _ = login(env)
    page = cl.get("/sup?date=2026-11-20&shift=afternoon").data.decode()
    assert "Minutes over" in page and "Breaks over 10" in page and "allowance" not in page.lower()
    assert page.index("Luis Diaz (test)") < page.index("Ana Ramos (test)")
    rows = list(csv.DictReader(io.StringIO(cl.get("/sup/export.csv?date=2026-11-20&shift=afternoon").data.decode())))
    assert [(r["associate"], r["break_minutes"], r["breaks_over_limit"], r["minutes_over"], r["flags"]) for r in rows] == [
        ("Luis Diaz (test)", "6.0; 13.0", "1", "3.0", "1 over 10"), ("Ana Ramos (test)", "9.0; 9.0", "0", "0.0", "")]
    det = list(csv.DictReader(io.StringIO(cl.get("/sup/export-breaks.csv?date=2026-11-20&shift=afternoon").data.decode())))
    assert [(r["associate"], r["break_no"], r["over_by_min"]) for r in det] == [
        ("Ana Ramos (test)", "1", "0.0"), ("Luis Diaz (test)", "1", "0.0"),
        ("Ana Ramos (test)", "2", "0.0"), ("Luis Diaz (test)", "2", "3.0")]


def test_scan_results(env):
    tok = env.token(env.ana)
    r = scan(env, tok).get_json()
    assert (r["result"], r["break_no"], r["break_s"], r["extra_break"]) == ("out", 1, 600, False)
    env.clock.add(minutes=12, seconds=10)
    r = scan(env, tok).get_json()
    assert (r["result"], r["this_s"], r["over_s"], r["over_limit"]) == ("in", 730, 130, True)
    assert "left_s" not in r and "used_s" not in r


@pytest.mark.skipif(_chromium() is None, reason="no cached headless Chromium / playwright")
def test_break_state_colours_in_browser():
    from playwright.sync_api import sync_playwright
    R = {"break_s": 600, "breaks_per_shift": 2, "break_warn_s": 480}
    cases = [  # (run s, break_no) -> (level, label, overText)
        (479, 1, "green", "1st break", ""), (480, 1, "amber", "1st break", ""), (600, 1, "amber", "1st break", ""),
        (601, 1, "hot", "1st break", "+0:01 over 10"), (730, 2, "hot", "2nd break", "+2:10 over 10"),
        (100, 2, "green", "2nd break", ""), (30, 3, "hot", "3rd break, not allowed", "+0:30 not allowed")]
    with sync_playwright() as p:
        br = p.chromium.launch(executable_path=_chromium())
        pg = br.new_page()
        pg.add_script_tag(content=(STATIC / "breakview.js").read_text())
        for run, no, level, label, text in cases:
            a = pg.evaluate(f"BTView.breakState({run * 1000}, {no}, {json.dumps(R)})")
            assert (a["level"], a["label"], a["overText"]) == (level, label, text), (run, no, a)
        assert pg.evaluate("typeof BTView.allowance") == "undefined"
        br.close()


@pytest.mark.skipif(_chromium() is None, reason="no cached headless Chromium / playwright")
def test_hot_card_is_bright_red_and_respects_reduced_motion():
    from playwright.sync_api import sync_playwright
    css = (STATIC / "kiosk.css").read_text()
    html = f"<style>{css}</style><ul class='people size-l'><li id='h' class='person hot'><span class='p-name'>X</span>" \
           f"<span class='p-timer'>12:00</span><span class='p-since'>1st break</span><span class='p-left'>+2:00 over 10</span></li></ul>"
    with sync_playwright() as p:
        br = p.chromium.launch(executable_path=_chromium())
        for motion, anim in (("no-preference", "hotglow"), ("reduce", "none")):
            pg = br.new_page(reduced_motion=motion)
            pg.set_content(html)
            st = pg.evaluate("(() => { const s = getComputedStyle(document.getElementById('h'));"
                             " return [s.backgroundColor, s.animationName, getComputedStyle(document.querySelector('#h .p-timer')).color]; })()")
            assert st == ["rgb(211, 47, 47)", anim, "rgb(255, 255, 255)"], (motion, st)
            pg.close()
        br.close()
