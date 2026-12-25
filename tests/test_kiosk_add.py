"""Lead adds a new associate at the scan page ("Can't scan?" + PIN), IT 2026-11-20."""
from datetime import timedelta

import psycopg

from breaktracker.store import SQL_DIR, Store
from breaktracker.web import service as svc
from breaktracker.web.app import create_app
from test_web import KIOSK, T0, env, kpost, login  # noqa: F401  (env is a fixture)


def pin_token(e, pin="246810", ip="10.0.70.50"):
    r = kpost(e, "/api/kiosk/pin", {"pin": pin}, ip=ip)
    assert r.status_code == 200
    return r.get_json()["token"]


def add(e, tok, first, last, emp=None, force=False):
    return kpost(e, "/api/kiosk/associate", {"first_name": first, "last_name": last, "employee_id": emp, "force": force}, tok)


def test_create_via_pin_flow_then_mark_on_break(env):
    tok = pin_token(env)
    r = add(env, tok, "  José ", "O’Neil-Pérez", "E77")
    assert r.status_code == 200, r.get_json()
    j = r.get_json()
    assert j["result"] == "created" and j["associate"]["name"] == "José O'Neil-Pérez" and j["forced"] is False
    aid = j["associate"]["id"]
    row = env.c.execute("SELECT * FROM bt_associate WHERE id=%s", (aid,)).fetchone()
    assert row["created_by"] == env.lead and row["created_via"] == "kiosk" and row["active"]
    assert row["badge_printed_at"] is None and svc.normalize_code(row["badge_token"]) == row["badge_token"]
    assert row["employee_id"] == "E77" and row["created_at"] == T0
    # the follow-up token marks ON BREAK (normal manual entry by that lead)
    m = kpost(env, "/api/kiosk/manual", {"associate_id": aid, "expect": "out"}, j["token"]).get_json()
    assert m["result"] == "out" and m["method"] == "manual"
    s = env.c.execute("SELECT method, entered_by FROM bt_scan WHERE associate_id=%s", (aid,)).fetchone()
    assert s == {"method": "manual", "entered_by": env.lead}
    # the new badge works right away
    from test_web import scan
    env.clock.add(minutes=9)
    assert scan(env, row["badge_token"]).get_json()["result"] == "in"
    met = env.app.test_client().get("/metrics").data.decode()
    assert "breaktracker_kiosk_associates_created_total 1.0" in met and "José" not in met


def test_rejected_without_valid_token(env):
    assert add(env, None, "Maria", "Lopez").status_code == 401
    assert add(env, "garbage.token.value", "Maria", "Lopez").status_code == 401
    tok = pin_token(env)
    env.clock.add(seconds=121)
    assert add(env, tok, "Maria", "Lopez").status_code == 401                 # expired (2 min)
    tok = pin_token(env)
    assert add(env, tok, "Maria", "Lopez").status_code == 200
    assert add(env, tok, "Pedro", "Gomez").status_code == 401                 # one create per PIN
    follow = add(env, pin_token(env), "Rosa", "Vega").get_json()["token"]
    assert add(env, follow, "Hector", "Diaz").status_code == 401              # follow-up token: mark only
    cl = env.app.test_client()
    assert cl.get("/api/kiosk/search?q=ro", headers={"X-BT": "1", "X-Manual-Token": follow}, environ_base=KIOSK).status_code == 401
    t2 = pin_token(env)
    kpost(env, "/api/kiosk/manual", {"associate_id": env.ana, "expect": "out"}, t2)
    assert add(env, t2, "Hector", "Diaz").status_code == 401                  # spent after the mark
    assert kpost(env, "/api/kiosk/associate", {"first_name": "A", "last_name": "B"}, tok, ip="192.168.1.9").status_code == 403
    assert env.c.execute("SELECT count(*) AS n FROM bt_associate WHERE created_via='kiosk'").fetchone()["n"] == 2


def test_duplicate_name_warning_and_create_anyway(env):
    existing = svc.add_associate(env.c, "Ana", "Ramos")
    tok = pin_token(env)
    r = add(env, tok, "ÁNA", "  ramos ")                                     # case + accent + spaces insensitive
    assert r.status_code == 409
    j = r.get_json()
    assert j["result"] == "possible_duplicate" and [m["id"] for m in j["matches"]] == [existing]
    assert j["matches"][0]["name"] == "Ana Ramos"
    assert env.c.execute("SELECT count(*) AS n FROM bt_associate WHERE created_via='kiosk'").fetchone()["n"] == 0
    r = add(env, tok, "ÁNA", "ramos", force=True)                             # same token still usable
    assert r.status_code == 200 and r.get_json()["forced"] is True
    # deactivated namesakes don't count
    svc.set_active(env.c, existing, False)
    other = r.get_json()["associate"]["id"]
    svc.set_active(env.c, other, False)
    assert add(env, pin_token(env), "Ana", "Ramos").get_json()["result"] == "created"


def test_duplicate_employee_id_refused(env):
    r = add(env, pin_token(env), "New", "Person", "t1")                      # Ana's ID (case-insensitive)
    assert r.status_code == 409 and r.get_json() == {"result": "employee_id_taken", "name": "Ana Ramos (test)"}
    svc.set_active(env.c, env.luis, False)
    r = add(env, pin_token(env), "New", "Person", "T2")                      # deactivated holder: still refused
    assert r.status_code == 409 and r.get_json()["name"] is None


def test_name_validation(env):
    tok = pin_token(env)
    for first, last in (("A", "Lopez"), ("Ana", "R2D2"), ("Ana<script>", "X"), ("Ana", "x" * 41),
                        ("--", "Lopez"), ("Ana", "Lopez (test)")):
        r = add(env, tok, first, last)
        assert r.status_code == 400 and r.get_json()["result"] == "invalid", (first, last)
    assert add(env, tok, "Ana", "Lopez", "E 7!").status_code == 400          # bad employee ID chars
    assert add(env, tok, "Mary Ann", "St-Pierre").status_code == 200


def test_daily_cap_per_supervisor(env, monkeypatch):
    env.cfg["web"]["kiosk_create_daily_max"] = 2
    app = create_app(env.cfg, now_fn=env.clock); app.testing = True
    e2 = type("E2", (), dict(app=app))
    names = iter(["Aa", "Bb", "Cc", "Dd", "Ee", "Ff"])
    assert add(e2, pin_token(e2), next(names), "One").status_code == 200
    assert add(e2, pin_token(e2), next(names), "Two").status_code == 200
    r = add(e2, pin_token(e2), next(names), "Three")
    assert r.status_code == 429 and r.get_json() == {"result": "cap_reached", "max": 2}
    boss = env.c.execute("SELECT id FROM bt_user WHERE username='boss'").fetchone()["id"]
    svc.set_pin(env.c, boss, "112233")                                       # another lead is not affected
    assert add(e2, pin_token(e2, "112233"), next(names), "Four").status_code == 200
    env.clock.add(days=1)                                                    # next day: allowed again
    assert add(e2, pin_token(e2), next(names), "Five").status_code == 200


def test_not_printed_list_and_supervisor_note(env):
    j = add(env, pin_token(env), "Carla", "Mendez", "E9").get_json()
    aid = j["associate"]["id"]
    cl, tok, _ = login(env)
    page = cl.get("/admin/associates").data.decode()
    assert "New, badge not printed" in page and "Carla Mendez" in page and ">lead<" in page
    sup = cl.get("/sup").data.decode()
    assert "Added today at the scan page" in sup and "Carla Mendez" in sup and "no badge yet" in sup
    sheet = cl.get(f"/admin/badges?id={aid}").data.decode()
    assert sheet.count('class="badge"') == 1 and f'data-ids="{aid}"' in sheet
    assert cl.post("/admin/badges/printed", json={"ids": str(aid)}).status_code == 400   # CSRF required
    r = cl.post("/admin/badges/printed", json={"ids": str(aid)}, headers={"X-CSRF": tok})
    assert r.get_json() == {"marked": 1}
    assert "New, badge not printed" not in cl.get("/admin/associates").data.decode()
    assert "badge printed" in cl.get("/sup").data.decode()
    svc.reissue_badge(env.c, aid)                                            # a new token needs a new print
    assert "Carla Mendez" in cl.get("/admin/associates").data.decode().split("New, badge not printed")[1][:2000]


def test_migration_004_on_v3_database_with_data(env):
    owner = env.dsn[0]
    with psycopg.connect(owner, autocommit=True) as c:
        c.execute("DROP TABLE bt_scan, bt_break, bt_meta, bt_associate, bt_user, bt_lockout")
        for f in ("001_schema.sql", "002_web.sql", "003_sessions.sql"):
            c.execute((SQL_DIR / f).read_text())
        assert c.execute("SELECT value FROM bt_meta WHERE key='schema_version'").fetchone()[0] == "3"
        c.execute("INSERT INTO bt_associate (first_name, last_name, badge_token) VALUES ('Old', 'Row', 'BTAAAAAAAAAAAAAAAB')")
        c.execute("INSERT INTO bt_user (username, role, pw_hash, session_version) VALUES ('it-lead', 'admin', 'x', 3)")
    Store(owner).apply_schema()
    Store(owner).apply_schema()                                              # idempotent
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT first_name, created_via, created_by, badge_printed_at FROM bt_associate").fetchall() \
            == [("Old", "admin", None, None)]
        assert c.execute("SELECT username, session_version FROM bt_user").fetchall() == [("it-lead", 3)]
        assert c.execute("SELECT value FROM bt_meta WHERE key='schema_version'").fetchone()[0] == "6"
        try:
            c.execute("UPDATE bt_associate SET created_via='hacker'"); raise AssertionError("check constraint missing")
        except psycopg.errors.CheckViolation:
            pass
