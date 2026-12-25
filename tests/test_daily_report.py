"""B17 daily report: numbers on a seeded multi-day scenario, 7-day repeat logic, self-contained HTML, idempotent
re-run, purge, /reports auth, timer unit, CLI, and screenshots (desktop + phone + index)."""
import copy
import re
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from breaktracker import config as config_mod
from breaktracker.store import Store
from breaktracker.web import report as rep
from breaktracker.web import service as svc
from breaktracker.web.app import create_app

ROOT = Path(__file__).resolve().parent.parent
SHOTS = ROOT / "screenshots"
NY = ZoneInfo("America/New_York")
D = date(2026, 11, 22)                                   # the workday reported
NOW = datetime(2026, 11, 23, 8, 30, tzinfo=timezone.utc)  # 03:30 ET on 11-23 (the timer run)


def at(d, hm):
    h, m = map(int, hm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=NY).astimezone(timezone.utc)


class Clock:
    def __init__(self, t): self.t = t
    def __call__(self): return self.t


@pytest.fixture
def env(dsn, monkeypatch, tmp_path):
    monkeypatch.setenv("BT_SECRET_KEY", "s" * 40)
    cfg = copy.deepcopy(config_mod.load(str(ROOT / "config" / "config.example.toml")))
    cfg["store"]["dsn"] = dsn[0]
    cfg["reports"]["dir"] = str(tmp_path / "reports")
    Store(dsn[0]).apply_schema()
    c = svc.connect(dsn[0])
    rules = svc.Rules.from_config(cfg)
    ids = {n: svc.add_associate(c, f, l, emp) for n, f, l, emp in [
        ("ana", "Ana", "Ramos", "P1001"), ("luis", "Luis", "Diaz", "P1002"), ("maria", "Maria", "Gonzalez", "P1003"),
        ("kim", "Kim", "Le", "P1004"), ("carlos", "Carlos", "Vega", "P1005")]}
    svc.create_user(c, "boss", "correct horse battery", "admin", "Boss Admin")
    svc.create_user(c, "lead", "lead password 123", "supervisor", "Lead One")
    lead = c.execute("SELECT id FROM bt_user WHERE username='lead'").fetchone()["id"]
    svc.set_pin(c, lead, "246810")
    yield type("E", (), dict(cfg=cfg, c=c, rules=rules, ids=ids, lead=lead, out=Path(cfg["reports"]["dir"]), dsn=dsn))
    c.close()


def brk(e, who, d, start, minutes, method="scan", by=None):
    svc.record(e.c, e.rules, e.ids[who], at(d, start), method, entered_by=by)
    if minutes is not None:
        svc.record(e.c, e.rules, e.ids[who], at(d, start) + timedelta(minutes=minutes), method, entered_by=by)


def seed(e):
    """Workday 11-22 plus history. Expected numbers are asserted in test_numbers."""
    # history: Ana over 3 days ago (inside 7 workdays), Luis over 10 days ago (outside)
    brk(e, "ana", D - timedelta(days=3), "08:00", 15)
    brk(e, "luis", D - timedelta(days=10), "08:00", 20)
    brk(e, "carlos", D - timedelta(days=1), "08:00", 8)
    # the workday
    brk(e, "ana", D, "06:00", 9)
    brk(e, "ana", D, "10:00", 12)                                            # over by 2
    assert svc.record(e.c, e.rules, e.ids["ana"], at(D, "12:00"), "scan")["result"] == "blocked"   # 3rd attempt
    brk(e, "luis", D, "07:00", 13)                                           # over by 3, 1st > 11
    brk(e, "luis", D, "11:00", 8)                                            # 2nd break after a long 1st -> warning
    brk(e, "maria", D, "16:00", 10, "manual", e.lead)                       # exactly 10:00 = within; 2 manual entries
    brk(e, "carlos", D, "16:05", 5)                                          # overlaps Maria -> 2 at once in the 4 PM hour
    brk(e, "kim", D, "17:00", None)                                          # no return
    svc.expire_open(e.c, e.rules, NOW)
    tz = e.rules.cal.tz
    svc.kiosk_create_associate(e.c, e.rules, e.lead, "Pedro", "Nuevo", None, at(D, "09:00"), tz)   # badge not printed
    # scan confirmation windows: 1 confirmed, 2 cancelled, 3 expired on the workday (+1 expired on another day)
    for i, (oc, d) in enumerate([("confirmed", D)] + [("cancelled", D)] * 2 + [("expired", D)] * 3 + [("expired", D - timedelta(days=1))]):
        e.c.execute("INSERT INTO bt_scan_window (token, reader, opened_at, shift_date, closed_at, outcome) "
                    "VALUES (%s, 'r', %s, %s, %s, %s)", (f"w{i}", at(d, "08:00"), d, at(d, "08:02"), oc))


def seed_tests(e):
    """IT 11-23: test entries and corrections are shown and tagged, never filtered."""
    boss = e.c.execute("SELECT id FROM bt_user WHERE username='boss'").fetchone()["id"]
    mg = svc.add_associate(e.c, "Test", "Person", "P0")
    svc.record(e.c, e.rules, mg, at(D, "08:30"), "scan")
    svc.record(e.c, e.rules, mg, at(D, "08:30") + timedelta(seconds=40), "scan")          # test name + under 60 s
    tst = svc.add_associate(e.c, "Rosa", "Medina (test)", "T1")
    svc.record(e.c, e.rules, tst, at(D, "09:00"), "scan")
    svc.record(e.c, e.rules, tst, at(D, "09:04"), "scan")
    res = svc.record(e.c, e.rules, e.ids["carlos"], at(D, "20:00"), "manual", entered_by=e.lead)
    assert svc.undo(e.c, e.rules, res["_receipt"], e.lead, at(D, "20:01"))["result"] == "undone"
    luis2 = e.c.execute("SELECT id FROM bt_break WHERE associate_id=%s AND start_ts=%s", (e.ids["luis"], at(D, "11:00"))).fetchone()["id"]
    svc.admin_edit_break(e.c, e.rules, luis2, at(D, "11:00"), at(D, "11:07"), boss, "lead scanned late", at(D, "23:00"))
    kim = e.c.execute("SELECT id FROM bt_break WHERE associate_id=%s", (e.ids["kim"],)).fetchone()["id"]
    svc.admin_delete_break(e.c, e.rules, kim, boss, "test scan by IT", NOW)


def test_test_and_correction_activity_is_shown_and_tagged(env):
    seed(env)
    seed_tests(env)
    data = rep.collect(env.c, env.rules, env.cfg, D, NOW)
    assert data["head"]["test_like"] == 2 and data["head"]["audit"] == 3
    assert data["head"]["breaks"] == 8 and data["head"]["no_return"] == 0           # Kim's deleted break no longer counts
    tb = {b.name: t for b, t in data["tests"]["breaks"]}
    assert tb == {"Test Person": ["test", "under 60 s"], "Rosa Medina (test)": ["test"]}
    acts = {(a["action"], a["name"], a["actor"]) for a in data["tests"]["audit"]}
    assert acts == {("undo", "Carlos Vega", "lead"), ("edit_break", "Luis Diaz", "boss"), ("delete_break", "Kim Le", "boss")}
    P = {p["name"]: p for p in data["people"]}
    assert ("test", "test entry") in P["Test Person"]["flags"] and ("fix", "corrected") in P["Luis Diaz"]["flags"]
    page = rep.render(data)
    for s_ in ("Test / correction activity", "Test-like entries (2)", "Undone and corrected (3)", "Test Person",
               "undid the OUT at 8:00 PM (break removed)", "deleted the break 5:00 PM-(no end)", "reason: test scan by IT",
               "start 11:00 AM -&gt; 11:00 AM, end 11:08 AM -&gt; 11:07 AM", "[corrected by boss]", "[under 60 s]"):
        assert s_ in page, s_
    # all history: live rows + removed rows from the audit trail, tagged
    rows = rep.history(env.c, env.rules, env.cfg, D - timedelta(days=30), D, NOW)
    removed = {(r["name"], r["flags"][0]) for r in rows if r["removed"]}
    assert removed == {("Carlos Vega", "undone by lead"), ("Kim Le", "deleted by boss: test scan by IT")}
    assert len([r for r in rows if not r["removed"]]) == 11                         # 8 today + 3 earlier days
    assert [r["date"] for r in rows] == sorted([r["date"] for r in rows], reverse=True)
    assert {r["name"] for r in rep.history(env.c, env.rules, env.cfg, D - timedelta(days=30), D, NOW, "test")} >= {
        "Test Person", "Rosa Medina (test)", "Kim Le"}
    assert rep.first_day(env.c, env.rules) == D - timedelta(days=10)


def test_reports_all_history_page_and_csv(env):
    seed(env)
    seed_tests(env)
    app = _app(env)
    anon = app.test_client()
    for url in ("/reports/all", "/reports/all.csv"):
        r = anon.get(url, environ_base={"REMOTE_ADDR": "10.0.70.50"}, headers={"X-BT": "1"})
        assert r.status_code == 302 and "/login" in r.headers["Location"]
    sup = _login(app, "lead", "lead password 123")
    r = sup.get("/reports/all")
    assert r.status_code == 200 and b"Test Person" in r.data and b"deleted by boss" in r.data and b"2026-11-12" in r.data
    r = sup.get("/reports/all?from=2026-11-22&to=2026-11-22&q=luis")
    assert b"Luis Diaz" in r.data and b"Ana Ramos" not in r.data and b"corrected by boss" in r.data
    c = sup.get("/reports/all.csv?from=2026-11-12&to=2026-11-22")
    assert c.status_code == 200 and c.headers["Content-Disposition"] == 'attachment; filename="break-history-2026-11-12-to-2026-11-22.csv"'
    lines = c.data.decode().splitlines()
    assert lines[0].startswith("workday,associate,employee_id,break_no") and len(lines) == 1 + 13
    assert any("Kim Le" in x and "removed" in x and "deleted by boss" in x for x in lines)
    assert sup.get("/reports/all?from=bad&to=2026-11-22").status_code == 200
    assert _login(_app(env, roles=["admin"]), "lead", "lead password 123").get("/reports/all.csv").status_code == 403


def test_numbers_and_needs_attention(env):
    seed(env)
    data = rep.collect(env.c, env.rules, env.cfg, D, NOW)
    h = data["head"]
    assert h["people"] == 5 and h["breaks"] == 7 and h["completed"] == 6
    assert h["within_pct"] == 66.7                    # 9, 8, 10:00, 5 of 6 finished breaks
    assert h["breaks_over"] == 2 and h["minutes_over"] == 5.0 and h["people_over"] == 2
    assert h["blocked"] == 1 and h["no_return"] == 1 and h["first_over_warnings"] == 1
    assert h["entries"] == 13 and h["manual"] == 2 and h["manual_pct"] == 15.4 and h["scan_pct"] == 84.6
    assert h["windows"]["cancelled"] == 2 and h["windows"]["expired"] == 3 and h["windows"]["confirmed"] == 1
    a = data["attention"]
    assert [p["name"] for p in a["over"]] == ["Luis Diaz", "Ana Ramos"]          # most minutes over first
    assert [(o["name"], len(o["days"])) for o in a["repeat"]] == [("Ana Ramos", 2)]  # Luis's old one is outside 7 days
    assert [b.name for b in a["no_return"]] == ["Kim Le"]
    assert [x["name"] for x in a["blocked"]] == ["Ana Ramos"]
    assert [x["first_name"] for x in a["not_printed"]] == ["Pedro"]
    # per hour: 2 breaks start in the 4 PM hour and 2 people were out at once
    four = next(x for x in data["hours"] if x["label"] == "4 PM")
    assert four["outs"] == 2 and four["peak"] == 2
    assert data["hours"][0]["label"] == "3 AM" and len(data["hours"]) == 24
    # per shift
    sh = {s["name"]: s for s in data["shifts"]}
    assert sh["morning"]["breaks"] == 4 and sh["morning"]["people_over"] == 2 and sh["morning"]["blocked"] == 1
    assert sh["afternoon"]["breaks"] == 3 and sh["afternoon"]["no_return"] == 1 and sh["afternoon"]["manual_pct"] == 40.0
    # trend: 7 workdays ending D; D-3 had Ana over, D-1 Carlos fine
    assert [t["date"] for t in data["trend"]][-1] == "2026-11-22" and len(data["trend"]) == 7
    tr = {t["date"]: t for t in data["trend"]}
    assert tr["2026-11-19"]["people_over"] == 1 and tr["2026-11-19"]["within_pct"] == 0.0
    assert tr["2026-11-21"]["within_pct"] == 100.0 and tr["2026-11-20"]["within_pct"] is None
    # leads
    L = {x["user"]: x for x in data["leads"]}
    assert L["lead"]["out"] == 1 and L["lead"]["in"] == 1 and L["lead"]["adds"] == 1 and not L["lead"]["flags"]
    # per associate flags
    P = {p["name"]: p for p in data["people"]}
    assert ("warn", "1st break over 11") in P["Luis Diaz"]["flags"]
    assert ("warn", "1 blocked attempt") in P["Ana Ramos"]["flags"]
    assert ("warn", "no return") in P["Kim Le"]["flags"]
    assert P["Maria Gonzalez"]["methods"] == ["manual by lead"] and not P["Maria Gonzalez"]["over_limit"]


def test_unusual_lead_and_own_break(env):
    seed(env)
    me = svc.add_associate(env.c, "Lead", "One", "P9")                 # the lead is also on the roster
    svc.record(env.c, env.rules, me, at(D, "13:00"), "manual", entered_by=env.lead)
    svc.record(env.c, env.rules, me, at(D, "13:05"), "manual", entered_by=env.lead)
    env.cfg["reports"]["manual_lead_threshold"] = 4
    data = rep.collect(env.c, env.rules, env.cfg, D, NOW)
    flags = data["attention"]["leads"][0]["flags"]
    assert any("4 manual entries" in f for f in flags) and any("own break" in f for f in flags)


def test_html_self_contained_idempotent_and_purge(env):
    seed(env)
    (env.out).mkdir(parents=True)
    old = env.out / "2026-08-01.html"; old.write_text("old")
    (env.out / "2026-08-01.json").write_text("{}")
    p = rep.write_report(env.c, env.rules, env.cfg, D, NOW)
    assert p == env.out / "2026-11-22.html" and not old.exists()                     # 90-day purge
    page = p.read_text()
    first = p.read_bytes()
    for bad in ("http://", "https://", "<link", "src=", "@import", "url(", "fetch(", "XMLHttpRequest", " style=\""):
        assert bad not in page, bad
    assert page.count("<style>") == 1 and page.count("<script>") == 1
    for s in ("Needs attention", "Breaks per hour", "Per shift", "7-day trend", "Every associate", "Per lead",
              "Luis Diaz", "+3.0 min", "2 breaks x 10 min per workday", "Workday resets at <b>03:00</b>", "HR data", "<svg"):
        assert s in page, s
    assert page.index("Luis Diaz") < page.index("Ana Ramos")
    assert "@media print" in page and "prefers-color-scheme:dark" in page
    files = sorted(x.name for x in env.out.iterdir())
    assert files == ["2026-11-22.html", "2026-11-22.json", "index.html"]
    p2 = rep.write_report(env.c, env.rules, env.cfg, D, NOW)                       # re-run overwrites, same bytes
    assert p2.read_bytes() == first and sorted(x.name for x in env.out.iterdir()) == files
    s = rep.list_summaries(env.out)[0]
    assert s["date"] == "2026-11-22" and s["people_over"] == 2 and s["within_pct"] == 66.7
    assert "Ramos" not in (env.out / "2026-11-22.json").read_text()              # index data has no names
    assert (p.stat().st_mode & 0o777) == 0o640


def test_empty_day_and_default_day(env):
    assert rep.default_day(env.rules, NOW) == D                                    # 03:30 on 11-23 -> 11-22
    assert rep.default_day(env.rules, datetime(2026, 11, 23, 7, 59, tzinfo=timezone.utc)) == date(2026, 11, 21)  # 02:59 ET
    page = rep.render(rep.collect(env.c, env.rules, env.cfg, D, NOW))
    assert "Clean workday" in page and "No breaks recorded" in page


def test_cli_backfill_all_from_first_row(env, monkeypatch):
    from breaktracker.web.__main__ import main
    seed(env)
    monkeypatch.setenv("BREAKTRACKER_DSN", env.dsn[0])
    out = env.out.parent / "all"
    assert main(["-c", str(ROOT / "config" / "config.example.toml"), "daily-report", "--all", "--out", str(out), "--no-purge"]) == 0
    days = sorted(x.stem for x in out.glob("????-??-??.html"))
    last = rep.default_day(env.rules, svc.utcnow())
    assert days[0] == "2026-11-12" and days[-1] == last.isoformat()                 # first row (D-10) .. yesterday
    assert len(days) == (last - date(2026, 11, 12)).days + 1                        # every day, none skipped
    ix = (out / "index.html").read_text()
    assert all(f"{d_}.html" in ix for d_ in days)


def test_cli_daily_report_range(env, monkeypatch, capsys):
    from breaktracker.web.__main__ import main
    seed(env)
    monkeypatch.setenv("BREAKTRACKER_DSN", env.dsn[0])
    out = env.out.parent / "cli"
    assert main(["-c", str(ROOT / "config" / "config.example.toml"), "daily-report", "--from", "2026-11-20",
                 "--to", "2026-11-22", "--out", str(out), "--no-purge"]) == 0
    assert sorted(x.name for x in out.glob("*.html")) == ["2026-11-20.html", "2026-11-21.html", "2026-11-22.html", "index.html"]
    assert "2026-11-21.html" in (out / "index.html").read_text()


# ---------------------------------------------------------------- /reports in the app
def _app(env, roles=None, public=None):
    if roles is not None:
        env.cfg["reports"]["roles"] = roles
    if public is not None:
        env.cfg["reports"]["public_daily"] = public
    app = create_app(env.cfg, now_fn=Clock(NOW))
    app.testing = True
    return app


def _login(app, user, pw):
    cl = app.test_client()
    cl.get("/login", environ_base={"REMOTE_ADDR": "10.0.60.26"})
    with cl.session_transaction() as s:
        tok = s["csrf"]
    r = cl.post("/login", data={"username": user, "password": pw, "csrf": tok}, environ_base={"REMOTE_ADDR": "10.0.60.26"})
    assert r.status_code == 302
    return cl


def test_reports_auth_and_serving(env):
    seed(env)
    rep.write_report(env.c, env.rules, env.cfg, D, NOW)
    app = _app(env, public=False)
    anon = app.test_client()
    for url in ("/reports", "/reports/latest", "/reports/2026-11-22", "/reports/2026-11-22/download"):
        r = anon.get(url, environ_base={"REMOTE_ADDR": "10.0.60.26"})
        assert r.status_code == 302 and "/login" in r.headers["Location"], url
        # the scan-page client (break-room browser, no login, scan header) gets no data either
        r = anon.get(url, headers={"X-BT": "1"}, environ_base={"REMOTE_ADDR": "10.0.70.50"})
        assert r.status_code == 302 and "/login" in r.headers["Location"], url
        assert anon.get(url, environ_base={"REMOTE_ADDR": "192.168.1.5"}).status_code == 403   # outside Example Site
    sup = _login(app, "lead", "lead password 123")
    ix = sup.get("/reports")
    assert ix.status_code == 200 and b"2026-11-22" in ix.data and b"66.7%" in ix.data and b"Download HTML" in ix.data
    assert b'href="/reports"' in sup.get("/sup").data                               # nav link
    r = sup.get("/reports/latest"); assert r.status_code == 302 and r.headers["Location"].endswith("/reports/2026-11-22")
    r = sup.get("/reports/2026-11-22")
    assert r.status_code == 200 and b"Luis Diaz" in r.data and b"Download HTML" in r.data
    csp = r.headers["Content-Security-Policy"]
    assert "'sha256-" in csp and "unsafe-inline" not in csp and "default-src 'none'" in csp
    assert r.headers["Cache-Control"] == "no-store"
    d = sup.get("/reports/2026-11-22/download")
    assert d.status_code == 200 and 'attachment; filename="break-report-2026-11-22.html"' == d.headers["Content-Disposition"]
    assert rep.APP_BAR.encode() in d.data and b"Download HTML" not in d.data      # the shared file has no app links
    assert sup.get("/reports/2026-11-21").status_code == 404
    assert sup.get("/reports/..%2Fetc").status_code == 404
    assert sup.get("/reports/2026-11-2x").status_code == 404
    # the public scan page is unchanged: no Reports link, no report data
    assert b"Reports" not in app.test_client().get("/", environ_base={"REMOTE_ADDR": "10.0.70.50"}).data


def test_reports_public_daily(env):
    """IT 2026-11-23: daily pages open without login on the Example Site network; history/CSV stay private."""
    seed(env)
    rep.write_report(env.c, env.rules, env.cfg, D, NOW)
    app = _app(env, public=True)
    anon = app.test_client()
    site = {"REMOTE_ADDR": "10.0.70.50"}
    assert anon.get("/reports", environ_base=site).status_code == 200
    r = anon.get("/reports/2026-11-22", environ_base=site)
    assert r.status_code == 200 and b"Luis Diaz" in r.data
    assert "'sha256-" in r.headers["Content-Security-Policy"]
    r = anon.get("/reports/latest", environ_base=site)
    assert r.status_code == 302 and r.headers["Location"].endswith("/reports/2026-11-22")
    d = anon.get("/reports/2026-11-22/download", environ_base=site)
    assert d.status_code == 200 and "attachment" in d.headers["Content-Disposition"]
    for url in ("/reports/all", "/reports/all.csv"):                       # full history stays behind login
        r = anon.get(url, environ_base=site)
        assert r.status_code == 302 and "/login" in r.headers["Location"], url
    for url in ("/reports", "/reports/2026-11-22"):                        # still Example Site-only
        assert anon.get(url, environ_base={"REMOTE_ADDR": "192.168.1.5"}).status_code == 403


def test_reports_admin_only_config(env):
    rep.write_report(env.c, env.rules, env.cfg, D, NOW)
    app = _app(env, roles=["admin"], public=False)
    sup = _login(app, "lead", "lead password 123")
    assert sup.get("/reports").status_code == 403 and sup.get("/reports/2026-11-22").status_code == 403
    assert b'href="/reports"' not in sup.get("/sup").data
    adm = _login(app, "boss", "correct horse battery")
    assert adm.get("/reports/2026-11-22").status_code == 200


def test_reports_index_empty(env):
    app = _app(env)
    sup = _login(app, "lead", "lead password 123")
    assert b"No reports yet" in sup.get("/reports").data
    assert sup.get("/reports/latest").status_code == 302


def test_timer_and_service_units():
    t = (ROOT / "deploy" / "systemd" / "break-tracker-report.timer").read_text()
    assert re.search(r"^OnCalendar=\*-\*-\* 03:30:00 America/New_York$", t, re.M)
    assert re.search(r"^Persistent=true$", t, re.M)
    s = (ROOT / "deploy" / "systemd" / "break-tracker-report.service").read_text()
    assert "User=breaktracker" in s and "ExecStart=/usr/bin/python3 -m breaktracker.web daily-report" in s
    assert "ReadWritePaths=/var/lib/break-tracker/reports" in s and "StandardOutput" not in s   # journald
    ex = (ROOT / "config" / "config.example.toml").read_text()
    assert 'dir = "/var/lib/break-tracker/reports"' in ex and 'roles = ["admin", "supervisor"]' in ex


# ---------------------------------------------------------------- screenshots
def test_report_screenshots(env):
    from test_live_view import _chromium
    exe = _chromium()
    if exe is None:
        pytest.skip("no cached headless Chromium / playwright")
    from playwright.sync_api import sync_playwright
    from werkzeug.serving import make_server
    seed(env)
    # a fuller day for the picture
    more = [("Siobhan", "O'Sullivan"), ("Jean-Baptiste", "Okonkwo"), ("Rosa", "Medina"), ("Tom", "Nguyen"),
            ("Aisha", "Bello"), ("Marco", "Silva"), ("Lucia", "Torres"), ("Dev", "Patel")]
    for i, (f, l) in enumerate(more):
        aid = svc.add_associate(env.c, f, l, f"P20{i}")
        for j, (hm, mins) in enumerate([(f"{5 + i}:{10 * (i % 5):02d}", 7 + (i * 1.7) % 6), (f"{16 + i % 6}:{5 * i % 60:02d}", 8 + (i * 2.3) % 7)]):
            svc.record(env.c, env.rules, aid, at(D, hm), "scan")
            svc.record(env.c, env.rules, aid, at(D, hm) + timedelta(minutes=mins), "scan")
        for k in range(1, 7):
            if (i + k) % 3 == 0:
                svc.record(env.c, env.rules, aid, at(D - timedelta(days=k), "09:00"), "scan")
                svc.record(env.c, env.rules, aid, at(D - timedelta(days=k), "09:00") + timedelta(minutes=9 + (i + k) % 4), "scan")
    seed_tests(env)
    for k in (1, 2):
        rep.write_report(env.c, env.rules, env.cfg, D - timedelta(days=k), NOW)
    rep.write_report(env.c, env.rules, env.cfg, D, NOW)
    app = _app(env)
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    SHOTS.mkdir(exist_ok=True)
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        with sync_playwright() as p:
            br = p.chromium.launch(executable_path=exe)
            for name, vp, mobile in (("46-report-desktop.png", {"width": 1366, "height": 900}, False),
                                     ("47-report-phone.png", {"width": 390, "height": 844}, True)):
                pg = br.new_page(viewport=vp, is_mobile=mobile, device_scale_factor=2 if mobile else 1)
                pg.goto(base + "/login")
                pg.fill("input[name=username]", "lead"); pg.fill("input[name=password]", "lead password 123")
                pg.click("button.primary")
                pg.goto(base + "/reports/latest")
                pg.wait_for_selector("#people")
                errs = []
                pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
                pg.fill("#q", "")
                assert pg.evaluate("document.getElementById('qn').textContent").endswith(" of 14")   # JS ran under the CSP
                pg.screenshot(path=str(SHOTS / name), full_page=True)
                if not mobile:
                    pg.fill("#q", "luis")
                    assert pg.inner_text("#qn") == "1 of 14"
                    pg.fill("#q", "")
                    pg.click("#people thead th[data-k=over]")
                    pg.click("#people thead th[data-k=over]")                      # descending
                    ov = pg.eval_on_selector_all("#people tbody tr td:nth-child(5)", "els => els.map(e => +e.dataset.v)")
                    assert ov == sorted(ov, reverse=True) and ov[0] > 0
                    sec = pg.locator("section", has_text="Test / correction activity")
                    sec.screenshot(path=str(SHOTS / "49-report-test-corrections.png"))
                    pg.goto(base + "/reports")
                    pg.screenshot(path=str(SHOTS / "48-reports-index.png"), full_page=True)
                    pg.goto(base + "/reports/all?from=2026-11-21&to=2026-11-22")
                    pg.screenshot(path=str(SHOTS / "50-reports-all-history.png"), full_page=True)
                    assert pg.locator("nav a", has_text="Reports").count() == 1
                assert not errs, errs
                pg.close()
            br.close()
    finally:
        srv.shutdown()
