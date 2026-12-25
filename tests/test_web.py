"""QR kiosk web app: toggle, debounce, badges, IP/key restriction, auth, CSV, manual entry, PIN lockout."""
import copy
import csv
import io
import re
from datetime import datetime, timedelta, timezone

import numpy as np
import psycopg
import pytest

from breaktracker import config as config_mod
from breaktracker.store import Store
from breaktracker.web import service as svc
from breaktracker.web.app import create_app
from breaktracker.web.qr import qr_matrix, qr_svg

KEY = "k" * 32
T0 = datetime(2026, 11, 20, 23, 0, tzinfo=timezone.utc)     # 18:00 ET, night shift of 11-20


class Clock:
    def __init__(self, t): self.t = t
    def __call__(self): return self.t
    def add(self, **kw): self.t += timedelta(**kw)


@pytest.fixture
def env(dsn, monkeypatch):
    monkeypatch.setenv("BT_SECRET_KEY", "s" * 40)
    cfg = copy.deepcopy(config_mod.DEFAULTS)
    cfg["store"]["dsn"] = dsn[0]
    Store(dsn[0]).apply_schema()
    clock = Clock(T0)
    app = create_app(cfg, now_fn=clock)
    app.testing = True
    c = svc.connect(dsn[0])
    ana = svc.add_associate(c, "Ana", "Ramos (test)", "T1")
    luis = svc.add_associate(c, "Luis", "Diaz (test)", "T2")
    svc.create_user(c, "boss", "correct horse battery", "admin", "Boss Admin")
    svc.create_user(c, "lead", "lead password 123", "supervisor", "Lead One")
    lead_id = c.execute("SELECT id FROM bt_user WHERE username='lead'").fetchone()["id"]
    svc.set_pin(c, lead_id, "246810")
    yield type("E", (), dict(app=app, cfg=cfg, clock=clock, c=c, ana=ana, luis=luis, lead=lead_id, dsn=dsn,
                             token=lambda aid: c.execute("SELECT badge_token FROM bt_associate WHERE id=%s", (aid,)).fetchone()["badge_token"]))
    c.close()


KIOSK = {"REMOTE_ADDR": "10.0.70.50"}


def scan(e, code, ip="10.0.70.50", hdr=True):
    cl = e.app.test_client()
    return cl.post("/api/scan", json={"code": code}, headers={"X-BT": "1"} if hdr else {}, environ_base={"REMOTE_ADDR": ip})


def login(e, user="boss", pw="correct horse battery"):
    cl = e.app.test_client()
    cl.get("/login")
    with cl.session_transaction() as s:
        tok = s["csrf"]
    r = cl.post("/login", data={"username": user, "password": pw, "csrf": tok})
    if r.status_code == 302:            # session is reset at login: take the new CSRF token
        cl.get("/sup")
        with cl.session_transaction() as s:
            tok = s["csrf"]
    return cl, tok, r


# ---------------------------------------------------------------- tokens / QR
def test_token_format_and_normalize():
    t = svc.new_token()
    assert re.match(r"^BT[A-Z2-7]{16}$", t)
    assert svc.normalize_code(" " + t.lower() + "\n") == t
    assert svc.normalize_code("Ana Ramos") is None and svc.normalize_code("") is None


def test_badge_qr_decodes_back_to_token_only():
    import cv2
    t = svc.new_token()
    svg = qr_svg(t)
    assert "Ana" not in svg
    # rasterize OUR svg path back to pixels and decode it with OpenCV
    n = int(re.search(r'viewBox="0 0 (\d+) \1"', svg).group(1))
    img = np.full((n, n), 255, np.uint8)
    for x, y in re.findall(r"M(\d+),(\d+)h1v1h-1z", svg):
        img[int(y), int(x)] = 0
    big = cv2.resize(img, (n * 10, n * 10), interpolation=cv2.INTER_NEAREST)
    data, _, _ = cv2.QRCodeDetector().detectAndDecode(big)
    assert data == t
    assert len(qr_matrix(t)) == n


# ---------------------------------------------------------------- toggle logic
def test_toggle_out_in_and_minutes(env):
    tok = env.token(env.ana)
    r = scan(env, tok).get_json()
    assert r["result"] == "out" and r["name"] == "Ana Ramos (test)" and r["time"] == "6:00 PM"
    env.clock.add(minutes=12, seconds=30)
    r = scan(env, tok).get_json()
    assert r["result"] == "in" and r["minutes"] == 12.5 and r["over"] is True
    row = env.c.execute("SELECT status, duration_s, out_method, in_method, associate_id, reader FROM bt_break").fetchone()
    assert row == {"status": "completed", "duration_s": 750, "out_method": "scan", "in_method": "scan",
                   "associate_id": env.ana, "reader": "DRY Break Room kiosk"}


def test_debounce_30s(env):
    tok = env.token(env.ana)
    scan(env, tok)
    env.clock.add(seconds=10)
    r = scan(env, tok).get_json()
    assert r["result"] == "debounced" and r["seconds"] == 10
    assert env.c.execute("SELECT count(*) AS n FROM bt_scan").fetchone()["n"] == 1   # doubles not stored
    env.clock.add(seconds=25)        # 35 s after the accepted scan
    assert scan(env, tok).get_json()["result"] == "in"


def test_no_return_after_cap_then_new_break(env):
    tok = env.token(env.ana)
    scan(env, tok)
    env.clock.add(minutes=70)
    r = scan(env, tok).get_json()
    assert r["result"] == "out" and r["prev_no_return"] is True
    st = [x["status"] for x in env.c.execute("SELECT status FROM bt_break ORDER BY start_ts").fetchall()]
    assert st == ["no_return", "open"]


def test_expire_marks_no_return(env):
    scan(env, env.token(env.luis))
    rules = env.app.extensions["bt_rules"]
    assert svc.expire_open(env.c, rules, T0 + timedelta(minutes=59)) == []
    assert svc.expire_open(env.c, rules, T0 + timedelta(minutes=61)) == ["DRY Break Room kiosk"]


def test_unknown_and_deactivated_and_reissued_badges(env):
    assert scan(env, "BT" + "A" * 16).get_json()["result"] == "unknown"
    assert scan(env, "random product barcode").get_json()["result"] == "unknown"
    old = env.token(env.ana)
    svc.reissue_badge(env.c, env.ana)
    assert scan(env, old).get_json()["result"] == "unknown"          # old QR revoked
    svc.set_active(env.c, env.luis, False)
    r = scan(env, env.token(env.luis)).get_json()
    assert r["result"] == "inactive"
    assert env.c.execute("SELECT count(*) AS n FROM bt_scan").fetchone()["n"] == 0


# ---------------------------------------------------------------- kiosk restriction
def test_scan_page_open_to_site_only_no_key(env):
    tok = env.token(env.ana)
    cl = env.app.test_client()
    for ip in ("10.0.70.50", "10.0.60.77", "10.0.50.5", "10.0.33.4"):        # any Example Site address, no key
        page = cl.get("/", environ_base={"REMOTE_ADDR": ip})
        assert page.status_code == 200 and b"Scan your badge" in page.data, ip
    assert cl.get("/scan", environ_base=KIOSK).status_code == 200
    assert scan(env, tok, ip="10.0.60.77").get_json()["result"] == "out"
    for ip in ("192.168.1.20", "10.1.0.5", "172.16.0.1", "8.8.8.8"):             # outside Example Site: refused everywhere
        for url in ("/", "/scan", "/login", "/sup", "/admin/associates", "/healthz"):
            assert cl.get(url, environ_base={"REMOTE_ADDR": ip}).status_code == 403, (ip, url)
        assert scan(env, tok, ip=ip).status_code == 403
    assert scan(env, tok, hdr=False).status_code == 403                           # no X-BT header (cross-site form)
    old = cl.get("/kiosk?k=whatever", environ_base=KIOSK)
    assert old.status_code == 302 and old.headers["Location"].endswith("/scan")
    page = cl.get("/scan", environ_base=KIOSK)
    assert "script-src 'self'" in page.headers["Content-Security-Policy"]
    assert b"http" not in re.sub(rb'xmlns="http://www.w3.org/2000/svg"', b"", page.data)  # no CDN / external URLs
    assert b"focusbar" in page.data and b"data-key" not in page.data


def test_metrics_restricted_and_nameless(env):
    scan(env, env.token(env.ana))
    cl = env.app.test_client()
    assert cl.get("/metrics", environ_base={"REMOTE_ADDR": "10.0.70.50"}).status_code == 403
    txt = cl.get("/metrics", environ_base={"REMOTE_ADDR": "127.0.0.1"}).data.decode()
    assert 'breaktracker_on_break_now{reader="DRY Break Room kiosk"} 1.0' in txt
    assert "Ana" not in txt and "Ramos" not in txt


# ---------------------------------------------------------------- auth
def test_login_required_roles_and_lockout(env):
    cl = env.app.test_client()
    assert cl.get("/sup").status_code == 302
    assert cl.get("/api/onbreak").status_code == 401
    lc, _, r = login(env, "lead", "lead password 123")
    assert r.status_code == 302 and lc.get("/sup").status_code == 200
    assert lc.get("/admin/associates").status_code == 403            # supervisor is not admin
    ac, _, _ = login(env)
    assert ac.get("/admin/associates").status_code == 200
    # 5 wrong passwords lock the IP for 5 minutes, even for the right password
    for _ in range(5):
        assert login(env, "boss", "wrong password!!")[2].status_code == 401
    assert login(env)[2].status_code == 429
    env.clock.add(minutes=6)
    assert login(env)[2].status_code == 302


def test_csrf_enforced(env):
    cl, tok, _ = login(env)
    assert cl.post("/admin/associates/add", data={"first_name": "X", "last_name": "Y"}).status_code == 400
    assert cl.post("/admin/associates/add", data={"first_name": "X", "last_name": "Y (test)", "csrf": tok}).status_code == 302


def test_password_policy_and_hashing(env):
    with pytest.raises(ValueError):
        svc.create_user(env.c, "weak", "short", "supervisor")
    h = env.c.execute("SELECT pw_hash FROM bt_user WHERE username='boss'").fetchone()["pw_hash"]
    assert "correct horse" not in h and h.startswith(("scrypt:", "pbkdf2:"))


# ---------------------------------------------------------------- CSV
def test_csv_import_and_export(env):
    data = b"First Name,Last Name,Employee ID\nMaria,Lopez (test),T3\nMaria,Lopez (test),T3\n,,\nJose,,\n=cmd,Evil (test),\n"
    r = svc.import_csv(env.c, data)
    assert r["added"] == 2 and r["skipped"] == 1 and len(r["errors"]) == 1
    tok = env.token(env.ana)
    scan(env, tok); env.clock.add(minutes=9); scan(env, tok)
    cl, _, _ = login(env)
    out = cl.get("/sup/export-breaks.csv?date=2026-11-20")
    assert out.status_code == 200 and out.mimetype == "text/csv"
    rows = list(csv.reader(io.StringIO(out.data.decode())))
    assert rows[0][:5] == ["shift_date", "shift", "associate", "employee_id", "break_no"]
    assert rows[1][1] == "afternoon" and rows[1][2] == "Ana Ramos (test)" and rows[1][4] == "1"
    assert rows[1][7] == "9.0" and rows[1][8] == "completed"


def test_csv_export_neutralizes_formulas(env):
    aid = svc.add_associate(env.c, "=HYPERLINK(1)", "Evil (test)")
    scan(env, env.token(aid))
    cl, _, _ = login(env)
    txt = cl.get("/sup/export.csv?date=2026-11-20").data.decode()
    assert "'=HYPERLINK" in txt


# ---------------------------------------------------------------- manual entry
def test_manual_entry_from_supervisor_page_toggles_and_audits(env):
    cl, tok, _ = login(env, "lead", "lead password 123")
    res = cl.get("/api/search?q=ana").get_json()
    assert [x["name"] for x in res] == ["Ana Ramos (test)"] and res[0]["on_break"] is False
    assert cl.get("/api/search?q=T2").get_json()[0]["name"] == "Luis Diaz (test)"   # employee ID match
    h = {"X-CSRF": tok}
    r = cl.post("/api/manual", json={"associate_id": env.ana, "expect": "out"}, headers=h).get_json()
    assert r["result"] == "out" and r["method"] == "manual"
    env.clock.add(seconds=5)
    assert cl.post("/api/manual", json={"associate_id": env.ana, "expect": "in"}, headers=h).get_json()["result"] == "debounced"
    env.clock.add(minutes=8)
    # stale button (expects 'out' again) is refused instead of toggling the wrong way
    assert cl.post("/api/manual", json={"associate_id": env.ana, "expect": "out"}, headers=h).get_json()["result"] == "conflict"
    assert cl.post("/api/manual", json={"associate_id": env.ana, "expect": "in"}, headers=h).get_json()["result"] == "in"
    scans = env.c.execute("SELECT method, entered_by FROM bt_scan ORDER BY ts").fetchall()
    assert scans == [{"method": "manual", "entered_by": env.lead}] * 2
    b = env.c.execute("SELECT out_method, in_method, status FROM bt_break").fetchone()
    assert b == {"out_method": "manual", "in_method": "manual", "status": "completed"}
    page = cl.get("/sup?date=2026-11-20").data.decode()
    assert "manual 2" in page and "Manual entry" in page
    txt = cl.get("/sup/export-breaks.csv?date=2026-11-20").data.decode().splitlines()
    assert txt[1].endswith("manual,manual,manual")
    summ = list(csv.DictReader(io.StringIO(cl.get("/sup/export.csv?date=2026-11-20").data.decode())))
    assert summ[0]["manual_entries"] == "2"
    m = env.app.test_client().get("/metrics").data.decode()
    assert 'breaktracker_manual_entries_total{direction="out",reader="DRY Break Room kiosk"} 1.0' in m
    assert 'breaktracker_manual_entries_current_shift{reader="DRY Break Room kiosk"} 2.0' in m


def test_manual_entry_cannot_pick_inactive_or_unknown(env):
    svc.set_active(env.c, env.luis, False)
    cl, tok, _ = login(env)
    assert cl.get("/api/search?q=luis").get_json() == []
    r = cl.post("/api/manual", json={"associate_id": env.luis, "expect": "out"}, headers={"X-CSRF": tok}).get_json()
    assert r["result"] == "inactive"
    assert cl.post("/api/manual", json={"associate_id": 99999, "expect": "out"}, headers={"X-CSRF": tok}).get_json()["result"] == "unknown"
    assert cl.post("/api/manual", json={"associate_id": env.ana, "expect": "sideways"}, headers={"X-CSRF": tok}).status_code == 400
    assert cl.post("/api/manual", json={"associate_id": env.ana, "expect": "out"}).status_code == 400   # no CSRF


def kpost(e, url, body, tok=None, ip="10.0.70.50"):
    h = {"X-BT": "1"}
    if tok:
        h["X-Manual-Token"] = tok
    return e.app.test_client().post(url, json=body, headers=h, environ_base={"REMOTE_ADDR": ip})


def test_kiosk_pin_manual_flow_and_single_use_token(env):
    r = kpost(env, "/api/kiosk/pin", {"pin": "246810"})
    assert r.status_code == 200 and r.get_json()["supervisor"] == "Lead One"
    tok = r.get_json()["token"]
    cl = env.app.test_client()
    found = cl.get("/api/kiosk/search?q=ana", headers={"X-BT": "1", "X-Manual-Token": tok}, environ_base=KIOSK).get_json()
    assert found[0]["id"] == env.ana
    assert cl.get("/api/kiosk/search?q=ana", headers={"X-BT": "1"}, environ_base=KIOSK).status_code == 401
    r = kpost(env, "/api/kiosk/manual", {"associate_id": env.ana, "expect": "out"}, tok).get_json()
    assert r["result"] == "out" and r["method"] == "manual"
    assert kpost(env, "/api/kiosk/manual", {"associate_id": env.luis, "expect": "out"}, tok).status_code == 401  # used
    assert env.c.execute("SELECT entered_by FROM bt_scan").fetchone()["entered_by"] == env.lead
    tok2 = kpost(env, "/api/kiosk/pin", {"pin": "246810"}).get_json()["token"]
    env.clock.add(seconds=121)                                          # token expires after 2 min
    assert kpost(env, "/api/kiosk/manual", {"associate_id": env.luis, "expect": "out"}, tok2).status_code == 401
    assert kpost(env, "/api/kiosk/pin", {"pin": "246810"}, ip="192.168.5.5").status_code == 403   # outside Example Site


def test_kiosk_pin_lockout_after_5_wrong(env):
    for i in range(4):
        assert kpost(env, "/api/kiosk/pin", {"pin": "000000"}).status_code == 403
    r = kpost(env, "/api/kiosk/pin", {"pin": "000000"})
    assert r.status_code == 423 and r.get_json()["seconds"] == 300
    assert kpost(env, "/api/kiosk/pin", {"pin": "246810"}).status_code == 423    # right PIN still locked
    env.clock.add(minutes=4, seconds=50)
    assert kpost(env, "/api/kiosk/pin", {"pin": "246810"}).status_code == 423
    env.clock.add(seconds=15)
    assert kpost(env, "/api/kiosk/pin", {"pin": "246810"}).status_code == 200
    m = env.app.test_client().get("/metrics").data.decode()
    assert "breaktracker_kiosk_pin_failures_total 5.0" in m


def test_pins_are_unique_and_hashed(env):
    boss = env.c.execute("SELECT id FROM bt_user WHERE username='boss'").fetchone()["id"]
    with pytest.raises(ValueError):
        svc.set_pin(env.c, boss, "246810")           # already the lead's PIN
    with pytest.raises(ValueError):
        svc.set_pin(env.c, boss, "12ab")
    h = env.c.execute("SELECT pin_hash FROM bt_user WHERE id=%s", (env.lead,)).fetchone()["pin_hash"]
    assert "246810" not in h


# ---------------------------------------------------------------- admin pages, badges, data rules
def test_admin_pages_and_badge_sheet(env):
    cl, tok, _ = login(env)
    for url in ("/admin/associates", "/admin/users", "/sup"):
        assert cl.get(url).status_code == 200, url
    sheet = cl.get("/admin/badges").data.decode()
    assert sheet.count('class="badge"') == 2 and env.token(env.ana) not in sheet.replace("<svg", "")[:0] + ""
    assert "Ana Ramos (test)" in sheet and "<svg" in sheet
    assert env.token(env.ana) not in sheet          # token only inside the QR modules, never as text


def test_grafana_role_reads_bt_break_but_not_roster(env):
    scan(env, env.token(env.ana))
    with psycopg.connect(env.dsn[1]) as g:
        assert g.execute("SELECT count(*) FROM bt_break WHERE out_method='scan'").fetchone()[0] == 1
        for t in ("bt_associate", "bt_user", "bt_scan", "bt_lockout"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                g.execute(f"SELECT 1 FROM {t}")
            g.rollback()


def test_wipe_mock_and_single_writer_guard(env):
    from breaktracker.web.__main__ import guard_single_writer
    scan(env, env.token(env.ana))
    real = svc.add_associate(env.c, "Real", "Person")
    assert svc.wipe_mock(env.c) == {"scans": 1, "breaks": 1, "associates": 2}
    assert [r["last_name"] for r in env.c.execute("SELECT last_name FROM bt_associate").fetchall()] == ["Person"]
    guard_single_writer(env.dsn[0], "heartbeat_collector", "heartbeat_web", T0)
    with pytest.raises(SystemExit):
        guard_single_writer(env.dsn[0], "heartbeat_web", "heartbeat_collector", T0 + timedelta(seconds=30))
    guard_single_writer(env.dsn[0], "heartbeat_web", "heartbeat_collector", T0 + timedelta(minutes=5))


# ---------------------------------------------------------------- sessions (IT 11-20)
def test_one_session_per_user(env):
    first, _, _ = login(env, "lead", "lead password 123")
    assert first.get("/sup").status_code == 200
    second, _, _ = login(env, "lead", "lead password 123")          # same user logs in elsewhere
    assert second.get("/sup").status_code == 200
    r = first.get("/sup")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    assert first.get("/api/onbreak").status_code == 401
    boss, _, _ = login(env)                                         # other users are not affected
    assert second.get("/sup").status_code == 200 and boss.get("/sup").status_code == 200


def test_idle_timeout_30_min(env):
    cl, _, _ = login(env, "lead", "lead password 123")
    env.clock.add(minutes=29)
    assert cl.get("/sup").status_code == 200                        # activity resets the idle timer
    env.clock.add(minutes=29)
    assert cl.get("/sup").status_code == 200
    env.clock.add(minutes=31)
    r = cl.get("/sup")
    assert r.status_code == 302
    assert "session ended" in cl.get(r.headers["Location"]).data.decode()


def test_auto_refresh_capped_at_12h(env):
    cl, _, _ = login(env, "lead", "lead password 123")
    for _ in range(int(11.9 * 60 / 5)):                             # live page refreshing every 5 min of fake time
        env.clock.add(minutes=5)
        assert cl.get("/api/onbreak").status_code == 200
    env.clock.add(minutes=15)                                        # now 12 h 05 min since login
    assert cl.get("/api/onbreak").status_code == 401


def test_auto_refresh_does_not_count_when_disabled(env):
    env.cfg["web"]["refresh_keeps_alive"] = False
    app = create_app(env.cfg, now_fn=env.clock); app.testing = True
    e2 = type("E2", (), dict(app=app))
    cl, _, _ = login(e2, "lead", "lead password 123")
    for _ in range(6):
        env.clock.add(minutes=5)
        assert cl.get("/api/onbreak").status_code == 200
    env.clock.add(minutes=1)                                         # 31 min since the last real page view
    assert cl.get("/api/onbreak").status_code == 401


def test_password_reset_ends_session(env):
    cl, _, _ = login(env, "lead", "lead password 123")
    svc.set_password(env.c, env.lead, "brand new password 1")
    assert cl.get("/sup").status_code == 302
    assert login(env, "lead", "brand new password 1")[2].status_code == 302


# ---------------------------------------------------------------- shifts + users (IT 11-20)
def test_named_shifts_and_user_default_shift(env):
    c = env.c
    svc.create_user(c, "inbound", "inbound password 1", "supervisor")
    svc.create_user(c, "outbound", "outbound password 1", "supervisor")
    # 07:00 ET (12:00 UTC) on 11-20 -> morning; 18:00 ET -> afternoon; 00:30 ET next day -> afternoon of 11-20
    rules = env.app.extensions["bt_rules"]
    assert rules.cal.assign(datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)) == ("morning", T0.date())
    assert rules.cal.assign(T0) == ("afternoon", T0.date())
    assert rules.cal.assign(datetime(2026, 11, 21, 5, 30, tzinfo=timezone.utc)) == ("afternoon", T0.date())
    env.clock.t = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    tok = env.token(env.ana)
    scan(env, tok); env.clock.add(minutes=9); scan(env, tok)        # a morning break
    env.clock.t = T0
    scan(env, tok); env.clock.add(minutes=11); scan(env, tok)       # an afternoon break
    inb, _, _ = login(env, "inbound", "inbound password 1")
    outb, _, _ = login(env, "outbound", "outbound password 1")
    pin = inb.get("/sup").data.decode()
    pout = outb.get("/sup").data.decode()
    assert "Morning 2026-11-20" in pin and "Afternoon 2026-11-20" in pout
    assert "<td>9.0, 11.0</td>" in pin and "<td>9.0, 11.0</td>" in pout   # one row per person per WORKDAY (B15)
    allp = outb.get("/sup?shift=all&date=2026-11-20").data.decode()
    assert "All shifts" in allp and "<td>morning, afternoon</td>" in allp   # one row per workday
    rows = list(csv.reader(io.StringIO(inb.get("/sup/export.csv?date=2026-11-20").data.decode())))
    assert {r[1] for r in rows[1:]} == {"morning, afternoon"}
    rows = list(csv.reader(io.StringIO(inb.get("/sup/export.csv?date=2026-11-20&shift=all").data.decode())))
    assert [r[1] for r in rows[1:]] == ["morning, afternoon"]
    assert inb.get("/sup?shift=nonsense").status_code == 400


def test_cli_create_user_and_set_password(env, monkeypatch, tmp_path):
    from breaktracker.web import __main__ as cli
    cfgf = tmp_path / "c.toml"
    cfgf.write_text(f'[store]\ndsn = "{env.dsn[0]}"\n')
    answers = iter(["outbound password 1", "outbound password 1"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))
    assert cli.main(["-c", str(cfgf), "create-user", "outbound", "--role", "supervisor"]) == 0
    u = env.c.execute("SELECT role FROM bt_user WHERE username='outbound'").fetchone()
    assert u["role"] == "supervisor"
    cl, _, _ = login(env, "outbound", "outbound password 1")
    assert cl.get("/sup").status_code == 200
    answers = iter(["new outbound pass 22", "new outbound pass 22"])
    assert cli.main(["-c", str(cfgf), "set-password", "outbound"]) == 0
    assert cl.get("/sup").status_code == 302                         # reset ended the session
    assert login(env, "outbound", "new outbound pass 22")[2].status_code == 302
    answers = iter(["short", "short"])
    assert cli.main(["-c", str(cfgf), "set-password", "outbound"]) == 2   # policy enforced
    answers = iter(["aaaaaaaaaaaa1", "different123456"])
    assert cli.main(["-c", str(cfgf), "create-user", "inbound"]) == 2      # mismatch


def test_global_pin_lockout_across_addresses(env):
    for i in range(20):                                               # 4 tries each from 5 addresses
        ip = f"10.0.70.{100 + i // 4}"
        r = kpost(env, "/api/kiosk/pin", {"pin": "000000"}, ip=ip)
    assert r.status_code == 423
    assert kpost(env, "/api/kiosk/pin", {"pin": "246810"}, ip="10.0.70.200").status_code == 423
    env.clock.add(minutes=16)
    assert kpost(env, "/api/kiosk/pin", {"pin": "246810"}, ip="10.0.70.200").status_code == 200


# ---------------------------------------------------------------- encoding guard (CT 106 bug, 2026-11-20)
def test_refuses_sql_ascii_database(pg, monkeypatch, tmp_path):
    from breaktracker.store import EncodingError, Store as S
    from breaktracker.web import __main__ as cli
    pg.psql("DROP DATABASE IF EXISTS bt_sqlascii WITH (FORCE);")
    pg.psql("CREATE DATABASE bt_sqlascii ENCODING 'SQL_ASCII' LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0;")
    host = pg.get_uri().split("host=")[1]
    dsn = f"postgresql://postgres:@/bt_sqlascii?host={host}"
    with psycopg.connect(dsn) as c:
        assert c.execute("SHOW server_encoding").fetchone()[0] in ("SQL_ASCII", b"SQL_ASCII")
    with pytest.raises(EncodingError, match="needs UTF8"):
        S(dsn)
    monkeypatch.setenv("BT_SECRET_KEY", "s" * 40)
    cfg = copy.deepcopy(config_mod.DEFAULTS); cfg["store"]["dsn"] = dsn
    with pytest.raises(EncodingError):
        create_app(cfg)
    cfgf = tmp_path / "c.toml"; cfgf.write_text(f'[store]\ndsn = "{dsn}"\n')
    assert cli.main(["-c", str(cfgf), "serve"]) == 3
    pg.psql("DROP DATABASE IF EXISTS bt_sqlascii WITH (FORCE);")


def test_in_place_migration_from_deployed_schema(env, monkeypatch):
    """CT 106 has the 001+002 schema with data. Applying the current schema must keep the data and add
    session_version (no recreate)."""
    from breaktracker.store import SQL_DIR, Store as S
    owner = env.dsn[0]
    with psycopg.connect(owner, autocommit=True) as c:
        c.execute("DROP TABLE bt_scan, bt_break, bt_meta, bt_associate, bt_user, bt_lockout")
        c.execute((SQL_DIR / "001_schema.sql").read_text())
        c.execute((SQL_DIR / "002_web.sql").read_text())
        c.execute("INSERT INTO bt_associate (first_name, last_name, badge_token) VALUES ('Old', 'Row (test)', 'BTAAAAAAAAAAAAAAAB')")
        c.execute("INSERT INTO bt_user (username, role, pw_hash) VALUES ('it-lead', 'admin', 'x')")
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_name='bt_user' "
                         "AND column_name='session_version'").fetchone()[0] == 0
    S(owner).apply_schema()
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT username, session_version FROM bt_user").fetchall() == [("it-lead", 0)]
        assert c.execute("SELECT count(*) FROM bt_associate").fetchone()[0] == 1
        assert c.execute("SELECT value FROM bt_meta WHERE key='schema_version'").fetchone()[0] == "6"


def test_example_config_is_complete():
    from pathlib import Path
    c = config_mod.load(str(Path(__file__).resolve().parent.parent / "config" / "config.example.toml"))
    assert c["store"]["dsn"].startswith("postgresql:///breaktracker")
    assert [s["name"] for s in c["shifts"]["shift"]] == ["morning", "afternoon"]
    assert c["web"]["allowed_networks"][0] == "10.0.0.0/16" and "kiosk_networks" not in c["web"]
    assert c["web"]["user_shifts"] == {"inbound": "morning", "outbound": "afternoon"}
    assert c["web"]["idle_minutes"] == 30 and c["web"]["max_session_hours"] == 12


def test_find_qr_page_lead_login_accents_and_position_id(env):
    svc.add_associate(env.c, "Luis", "Santivañez", "12345678N")
    cl = env.app.test_client(); cl.environ_base["REMOTE_ADDR"] = "10.0.70.50"   # no login (IT 12-14)
    assert env.app.test_client().get("/qr?q=ana", environ_base={"REMOTE_ADDR": "8.8.8.8"}).status_code == 403  # Example Site only
    page = cl.get("/qr?q=santivanez").data.decode()                           # accent-insensitive
    assert page.count('class="badge"') == 1 and "Santivañez" in page and "<svg" in page
    assert cl.get("/qr?q=12345678n").data.decode().count('class="badge"') == 1  # Position ID, any case
    assert cl.get("/qr?q=LUIS").data.decode().count('class="badge"') == 2      # first name: both Luis
    assert cl.get("/qr?q=luis santi").data.decode().count('class="badge"') == 1  # every word must match
    none = cl.get("/qr?q=nobody").data.decode()
    assert 'class="badge"' not in none and "No associate found" in none
    assert cl.get("/qr").status_code == 200 and env.token(env.ana) not in cl.get("/qr?q=ana").data.decode()
