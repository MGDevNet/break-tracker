"""Scan page live view (IT 2026-11-20): public on-break list, name format, ordering, admin lock-down, JS helpers."""
import glob
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from breaktracker.web import service as svc
from breaktracker.web.app import create_app
from test_web import KIOSK, T0, env, login, scan  # noqa: F401

STATIC = Path(__file__).resolve().parent.parent / "breaktracker" / "web" / "static"


def live(e, ip="10.0.70.50", hdr=True, app=None):
    return (app or e.app).test_client().get("/api/scan/onbreak", headers={"X-BT": "1"} if hdr else {},
                                            environ_base={"REMOTE_ADDR": ip})


def test_public_name_format():
    assert svc.public_name("Maria", "Gonzalez Ruiz") == "Maria G."
    assert svc.public_name("José", "ñúñez") == "José Ñ."
    assert svc.public_name("Mary Ann", "o'Neil") == "Mary Ann O."
    assert svc.public_name("Ana", "") == "Ana"
    assert svc.public_name("Ana", "Ramos (test)") == "Ana R."
    assert svc.public_name("Maria", "Gonzalez Ruiz", "full") == "Maria Gonzalez Ruiz"


def test_live_endpoint_names_order_and_nothing_else(env):
    scan(env, env.token(env.luis))                       # Luis out at T0
    env.clock.add(minutes=3)
    scan(env, env.token(env.ana))                        # Ana out at T0+3
    third = svc.add_associate(env.c, "Zoe", "Alvarez")
    env.clock.add(minutes=1)
    scan(env, env.token(third))
    env.clock.add(minutes=2)
    r = live(env)
    assert r.status_code == 200
    j = r.get_json()
    assert set(j) == {"now", "warn_min", "limit_min", "people", "rules", "build", "scan_confirm"}   # B16: no personal data added
    assert j["rules"] == {"break_s": 600, "breaks_per_shift": 2, "break_warn_s": 480}
    assert j["warn_min"] == 8 and j["limit_min"] == 10 and j["now"] == env.clock.t.isoformat()   # UTC
    assert [p["name"] for p in j["people"]] == ["Luis Diaz (test)", "Ana Ramos (test)", "Zoe Alvarez"]   # longest first, full name
    assert all(set(p) == {"name", "start", "break_no", "first_over"} for p in j["people"])   # no used/remaining time
    assert j["people"][0]["start"] == T0.isoformat()
    body = r.data.decode()
    for leak in ('"T1"', '"T2"', '"id"', "associate_id", "badge", "employee"):
        assert leak not in body, leak
    env.clock.add(minutes=1)
    scan(env, env.token(env.luis))                                                    # Luis back
    assert [p["name"] for p in live(env).get_json()["people"]] == ["Ana Ramos (test)", "Zoe Alvarez"]
    env.clock.add(minutes=70)                                                         # past the 60 min cap
    assert live(env).get_json()["people"] == []


def test_live_endpoint_restrictions_and_initial_format(env):
    scan(env, env.token(env.ana))
    assert live(env, hdr=False).status_code == 403                    # needs X-BT
    assert live(env, ip="192.168.1.50").status_code == 403            # outside Example Site
    assert live(env, ip="10.0.60.33").status_code == 200             # any Example Site address, no login
    assert live(env).get_json()["people"][0]["name"] == "Ana Ramos (test)"       # default: full name
    env.cfg["web"]["public_name_format"] = "first_last_initial"
    app = create_app(env.cfg, now_fn=env.clock); app.testing = True
    assert live(env, app=app).get_json()["people"][0]["name"] == "Ana R."


def test_live_endpoint_legacy_rows_without_roster_link(env):
    with env.c.transaction():
        env.c.execute("INSERT INTO bt_break (associate, reader, start_ts, status, shift_name, shift_date) "
                      "VALUES ('Old Person', 'R', %s, 'open', 'afternoon', %s)", (T0 - timedelta(minutes=5), T0.date()))
    assert live(env).get_json()["people"] == [{"name": "Old Person", "start": (T0 - timedelta(minutes=5)).isoformat(),
                                               "break_no": 1, "first_over": False}]


def test_scan_page_layout_has_live_panel(env):
    page = env.app.test_client().get("/", environ_base=KIOSK).data.decode()
    for needle in ('id="people"', "In the break room now", "Nobody on break", 'id="scanbox"', "breakview.js",
                   'id="cantscan"', 'id="focusbar"', 'data-refresh-ms="5000"'):
        assert needle in page, needle


# ---------------------------------------------------------------- admin is IT's only
def test_supervisors_get_403_on_every_admin_route(env):
    cl, tok, _ = login(env, "lead", "lead password 123")
    rules = [r for r in env.app.url_map.iter_rules() if r.rule.startswith("/admin")]
    assert len(rules) >= 9
    checked = 0
    for r in rules:
        url = r.rule.replace("<int:aid>", str(env.ana)).replace("<int:uid>", str(env.lead)).replace("<what>", "pin").replace("<int:bid>", "1")
        for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
            resp = cl.open(url, method=m, data={"csrf": tok, "first_name": "X", "last_name": "Y", "pin": "111111",
                                                "password": "x" * 14, "active": "0", "ids": str(env.ana)},
                           headers={"X-CSRF": tok})
            assert resp.status_code == 403, (m, url, resp.status_code)
            checked += 1
    assert checked >= 12
    # nothing changed by those attempts
    assert env.c.execute("SELECT count(*) AS n FROM bt_associate").fetchone()["n"] == 2
    assert env.c.execute("SELECT active FROM bt_user WHERE id=%s", (env.lead,)).fetchone()["active"] is True
    # an admin still gets in
    admin, _, _ = login(env)
    assert admin.get("/admin/associates").status_code == 200


def test_leads_add_associates_only_through_pin_flow(env):
    from test_kiosk_add import add, pin_token
    cl, tok, _ = login(env, "lead", "lead password 123")
    assert cl.post("/admin/associates/add", data={"csrf": tok, "first_name": "Via", "last_name": "Admin"}).status_code == 403
    assert cl.post("/admin/associates/import", data={"csrf": tok}).status_code == 403
    r = add(env, pin_token(env), "Via", "Scanpage")
    assert r.status_code == 200
    row = env.c.execute("SELECT created_by, created_via FROM bt_associate WHERE last_name='Scanpage'").fetchone()
    assert row == {"created_by": env.lead, "created_via": "kiosk"}
    assert env.c.execute("SELECT count(*) AS n FROM bt_associate WHERE last_name='Admin'").fetchone()["n"] == 0


# ---------------------------------------------------------------- client-side helpers (headless Chromium)
def _chromium():
    exe = glob.glob(str(Path.home() / ".cache/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell"))
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except ImportError:
        return None
    return exe[0] if exe else None


@pytest.mark.skipif(_chromium() is None, reason="no cached headless Chromium / playwright")
def test_breakview_js_helpers():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        br = p.chromium.launch(executable_path=_chromium())
        pg = br.new_page()
        pg.add_script_tag(content=(STATIC / "breakview.js").read_text())
        ev = lambda js: pg.evaluate(js)  # noqa: E731
        assert ev("BTView.fmtElapsed(0)") == "00:00"
        assert ev("BTView.fmtElapsed(65000)") == "01:05"
        assert ev("BTView.fmtElapsed(10*60000+59999)") == "10:59"
        assert ev("BTView.fmtElapsed(61*60000+5000)") == "61:05"
        assert ev("BTView.fmtElapsed(-5000)") == "00:00"                       # clock skew never shows negative
        assert ev("[7.99, 8, 9.5, 10, 10.01].map(m => BTView.level(m*60000, 8, 10))") == \
            ["green", "amber", "amber", "amber", "red"]
        assert ev("[0, 6, 7, 12, 13, 20, 21, 35].map(n => BTView.layout(n))") == [
            {"cols": 1, "size": "l", "shown": 0, "more": 0}, {"cols": 1, "size": "l", "shown": 6, "more": 0},
            {"cols": 2, "size": "m", "shown": 7, "more": 0}, {"cols": 2, "size": "m", "shown": 12, "more": 0},
            {"cols": 2, "size": "s", "shown": 13, "more": 0}, {"cols": 2, "size": "s", "shown": 20, "more": 0},
            {"cols": 2, "size": "s", "shown": 19, "more": 2}, {"cols": 2, "size": "s", "shown": 19, "more": 16}]
        people = [{"name": "B", "start": "2026-11-20T23:05:00+00:00"}, {"name": "A", "start": "2026-11-20T23:01:00+00:00"},
                  {"name": "C", "start": "2026-11-20T23:05:00+00:00"}]
        assert ev(f"BTView.sortLongest({json.dumps(people)}).map(p => p.name)") == ["A", "B", "C"]
        br.close()


# ---------------------------------------------------------------- real page layout with many long names
LONG = [("Maria Guadalupe", "Gonzalez Hernandez de la Cruz"), ("Christopher", "Montgomery-Wellington"),
        ("Ana", "Ramos"), ("Jean-Baptiste", "Okonkwo-Fitzgerald"), ("Luis", "Diaz"), ("Anastasia", "Papadopoulou"),
        ("Bartholomew", "Vanderbilt"), ("Xiomara", "Castellanos Villanueva"), ("Kim", "Le"),
        ("Oluwaseun", "Adebayo-Johnson"), ("Siobhan", "O'Sullivan"), ("Guillermo", "Echeverria Zubizarreta"),
        ("Ngozi", "Chukwuemeka"), ("Mary Ann", "St-Pierre")]


def pg_more_count(more):
    return more[0]["text"].replace("more", "").replace("+", "").strip()


@pytest.mark.skipif(_chromium() is None, reason="no cached headless Chromium / playwright")
@pytest.mark.parametrize("n,viewport", [(14, (1920, 1080)), (14, (1366, 768)), (25, (1920, 1080)), (6, (1280, 800))])
def test_live_panel_layout_fits(env, n, viewport):
    import threading
    from playwright.sync_api import sync_playwright
    from werkzeug.serving import make_server
    for i in range(n):                                   # n people on break, long names, spread start times
        first, last = LONG[i % len(LONG)]
        aid = svc.add_associate(env.c, first, last if i < len(LONG) else f"{last} {i}")
        svc.record(env.c, env.app.extensions["bt_rules"], aid, T0 - timedelta(minutes=14) + timedelta(seconds=30 * i))
    srv = make_server("127.0.0.1", 0, env.app, threaded=True)
    port = srv.server_port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as p:
            br = p.chromium.launch(executable_path=_chromium())
            pg = br.new_page(viewport={"width": viewport[0], "height": viewport[1]})
            pg.goto(f"http://127.0.0.1:{port}/")
            import time as _t
            for _ in range(100):                         # (no wait_for_function: our CSP forbids eval)
                if pg.text_content("#count") == str(n):
                    break
                _t.sleep(0.1)
            assert pg.text_content("#count") == str(n)
            _t.sleep(0.3)
            geo = pg.evaluate("""() => {
                const panel = document.querySelector('.right').getBoundingClientRect();
                const cards = [...document.querySelectorAll('#people .person')].map(li => {
                    const r = li.getBoundingClientRect(), nm = li.querySelector('.p-name');
                    const lh = nm ? parseFloat(getComputedStyle(nm).lineHeight) : 0;
                    return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, more: li.classList.contains('more'),
                            lines: nm ? Math.round(nm.getBoundingClientRect().height / lh) : 0,
                            clipped: nm ? nm.scrollHeight > nm.clientHeight + 1 : false,
                            timer: li.querySelector('.p-timer') ? li.querySelector('.p-timer').textContent : '',
                            text: li.textContent,
                            level: li.className};
                });
                return {panel: {top: panel.top, bottom: panel.bottom, left: panel.left, right: panel.right},
                        cards, ulOverflowX: document.getElementById('people').scrollWidth > document.getElementById('people').clientWidth,
                        active: document.activeElement.id};
            }""")
            br.close()
    finally:
        srv.shutdown()
    cards, panel = geo["cards"], geo["panel"]
    people = [c for c in cards if not c["more"]]
    more = [c for c in cards if c["more"]]
    print(n, viewport, len(people), [c["text"] for c in more])
    assert len(people) + (int(pg_more_count(more)) if more else 0) == n
    assert (n <= 20) == (not more)                       # "+N more" only above 20
    for c in cards:                                      # every card fully inside the right panel
        assert c["top"] >= panel["top"] - 1 and c["bottom"] <= panel["bottom"] + 1, (n, viewport, c)
        assert c["left"] >= panel["left"] - 1 and c["right"] <= panel["right"] + 1, (n, viewport, c)
    assert all(1 <= c["lines"] <= 2 for c in people), [c["lines"] for c in people]   # long names: max 2 lines
    assert not geo["ulOverflowX"] and geo["active"] == "scan"                          # scanner keeps focus
    assert all(":" in c["timer"] for c in people)
    assert "hot" in people[0]["level"]                   # longest first, > 10 min = bright red
