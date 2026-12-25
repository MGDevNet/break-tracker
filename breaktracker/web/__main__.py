"""python -m breaktracker.web [-c config.toml] <command>

  serve                 run the web app (waitress) + expiry loop; the ONLY writer of bt_scan/bt_break
  create-admin USER     create the first admin (password prompted twice, never a default)
  create-user USER --role supervisor|admin [--full-name ..]   e.g. inbound / outbound (interactive password)
  set-password USER     reset a password (interactive); also ends that user's session
  seed-demo [--n 40]    TEST roster '(test)' + today's demo scans via the real toggle logic
  wipe-mock             delete every '(test)' scan/break/associate before go-live
  pilot-report [--date YYYY-MM-DD] [--days N]   per-workday pilot checks (names included; terminal only)
  daily-report [--date D | --from D --to D | --all] [--out DIR] [--no-purge]   (--all = first day with data .. yesterday)
                        B17: static HTML report per workday -> [reports] dir (default: the workday that just ended)
"""
from __future__ import annotations

import argparse
import getpass
import logging
import os
import random
import sys
import threading
import time
from datetime import timedelta

from .. import config as config_mod
from ..store import EncodingError, Store
from . import service as svc

HEARTBEAT = "heartbeat_web"
OTHER = "heartbeat_collector"


def guard_single_writer(dsn: str, mine: str, other: str, now) -> None:
    with svc.connect(dsn) as c:
        r = c.execute("SELECT value FROM bt_meta WHERE key=%s", (other,)).fetchone()
        if r:
            from datetime import datetime
            age = now - datetime.fromisoformat(r["value"])
            if age < timedelta(minutes=2):
                raise SystemExit(f"refusing to start: {other} is {int(age.total_seconds())} s old; "
                                 "stop the other writer first (only ONE writer of bt_break)")
        c.execute("INSERT INTO bt_meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
                  (mine, now.isoformat()))
        c.commit()


def expiry_loop(cfg, app, stop: threading.Event):
    rules = svc.Rules.from_config(cfg)
    m = app.extensions["bt_metrics"]
    while not stop.wait(30):
        try:
            with svc.connect(cfg["store"]["dsn"]) as c:
                now = svc.utcnow()
                for reader in svc.expire_open(c, rules, now):
                    m.no_return.labels(reader).inc()
                n = svc.window_expire_due(c, now, app.extensions.get("bt_window_s", 120))   # B16: nothing recorded
                if n:
                    m.scan_windows.labels("expired").inc(n)
                c.execute("UPDATE bt_meta SET value=%s WHERE key=%s", (now.isoformat(), HEARTBEAT))
                c.commit()
        except Exception:  # noqa: BLE001
            logging.exception("expiry loop failed")


def ask_password(prompt: str) -> str | None:
    pw = getpass.getpass(prompt)
    if pw != getpass.getpass("Repeat: "):
        print("passwords differ", file=sys.stderr)
        return None
    try:
        svc.check_password_policy(pw)
    except ValueError as e:
        print(e, file=sys.stderr)
        return None
    return pw


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="breaktracker.web")
    ap.add_argument("-c", "--config")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    ca = sub.add_parser("create-admin"); ca.add_argument("username"); ca.add_argument("--full-name", default="")
    cu = sub.add_parser("create-user"); cu.add_argument("username"); cu.add_argument("--full-name", default="")
    cu.add_argument("--role", choices=["supervisor", "admin"], default="supervisor")
    sp = sub.add_parser("set-password"); sp.add_argument("username")
    sd = sub.add_parser("seed-demo"); sd.add_argument("--n", type=int, default=40)
    sub.add_parser("wipe-mock")
    pr = sub.add_parser("pilot-report"); pr.add_argument("--date"); pr.add_argument("--days", type=int, default=1)
    dr = sub.add_parser("daily-report"); dr.add_argument("--date"); dr.add_argument("--from", dest="date_from")
    dr.add_argument("--to", dest="date_to"); dr.add_argument("--out"); dr.add_argument("--no-purge", action="store_true")
    dr.add_argument("--all", action="store_true", help="every workday from the first row in the DB to the one that just ended")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    cfg = config_mod.load(a.config)
    dsn = cfg["store"]["dsn"]
    try:
        st = Store(dsn)
        if a.cmd != "daily-report":      # the 03:30 report only reads: no DDL (no table locks) on the live DB
            st.apply_schema()
        st.close()
    except EncodingError as e:
        logging.error("REFUSING TO START: %s", e)
        return 3

    if a.cmd in ("create-admin", "create-user"):
        role = "admin" if a.cmd == "create-admin" else a.role
        pw = ask_password(f"New {role} password for '{a.username}' (12+ chars): ")
        if pw is None:
            return 2
        with svc.connect(dsn) as c:
            try:
                uid = svc.create_user(c, a.username, pw, role, a.full_name)
            except ValueError as e:
                print(e, file=sys.stderr); return 2
            except Exception:  # noqa: BLE001
                print(f"could not create '{a.username}' (username taken?)", file=sys.stderr); return 2
        print(f"{role} '{a.username}' created (id {uid})"); return 0

    if a.cmd == "set-password":
        with svc.connect(dsn) as c:
            u = c.execute("SELECT id FROM bt_user WHERE username=%s", (a.username.lower(),)).fetchone()
            if not u:
                print(f"no user '{a.username}'", file=sys.stderr); return 2
            pw = ask_password(f"New password for '{a.username}' (12+ chars): ")
            if pw is None:
                return 2
            try:
                svc.set_password(c, u["id"], pw)
            except ValueError as e:
                print(e, file=sys.stderr); return 2
        print(f"password for '{a.username}' changed; their current session is ended"); return 0

    if a.cmd == "pilot-report":
        from datetime import date as _date
        rules = svc.Rules.from_config(cfg)
        now = svc.utcnow()
        last = _date.fromisoformat(a.date) if a.date else svc.current_shift_date(rules, now)
        with svc.connect(dsn) as c:
            for i in reversed(range(max(1, a.days))):
                print(svc.format_pilot_report(svc.pilot_report(c, rules, last - timedelta(days=i), now)))
                print()
        return 0

    if a.cmd == "daily-report":
        from datetime import date as _date
        from . import report
        rules = svc.Rules.from_config(cfg)
        now = svc.utcnow()
        if a.all:
            with svc.connect(dsn) as c:
                d0 = report.first_day(c, rules)
            d1 = report.default_day(rules, now)
            if d0 is None or d0 > d1:
                print("no data yet: nothing to backfill"); return 0
            days = [d0 + timedelta(days=i) for i in range((d1 - d0).days + 1)]
        elif a.date_from or a.date_to:
            d0 = _date.fromisoformat(a.date_from or a.date_to)
            d1 = _date.fromisoformat(a.date_to or a.date_from)
            days = [d0 + timedelta(days=i) for i in range((d1 - d0).days + 1)]
        else:
            days = [_date.fromisoformat(a.date) if a.date else report.default_day(rules, now)]
        if not days or len(days) > 1000:
            print("bad date range", file=sys.stderr); return 2
        with svc.connect(dsn) as c:
            for d in days:
                print(report.write_report(c, rules, cfg, d, now, a.out, do_purge=not a.no_purge))
        return 0

    if a.cmd == "wipe-mock":
        with svc.connect(dsn) as c:
            print("wiped:", svc.wipe_mock(c)); return 0

    if a.cmd == "seed-demo":
        from ..sources.mock import FIRST, LAST_INITIAL
        rng = random.Random(53024)
        rules = svc.Rules.from_config(cfg)
        with svc.connect(dsn) as c:
            ids = []
            for i in range(a.n):
                ids.append(svc.add_associate(c, FIRST[i % len(FIRST)], f"{rng.choice(LAST_INITIAL)}. (test)", f"T{10000 + i}",
                                             created_via="cli"))
            now = svc.utcnow()
            n = 0
            for aid in rng.sample(ids, min(12, len(ids))):         # some breaks in the last hour
                t0 = now - timedelta(minutes=rng.uniform(5, 55))
                svc.record(c, rules, aid, t0, "scan"); n += 1
                if rng.random() < 0.6 and t0 + timedelta(minutes=8) < now:
                    svc.record(c, rules, aid, min(now, t0 + timedelta(minutes=rng.uniform(7, 16))), "scan"); n += 1
        print(f"seeded {a.n} TEST associates and {n} scans (wipe with: python3 -m breaktracker.web wipe-mock)"); return 0

    # serve
    from waitress import serve
    from .app import create_app
    guard_single_writer(dsn, HEARTBEAT, OTHER, svc.utcnow())
    app = create_app(cfg)
    stop = threading.Event()
    threading.Thread(target=expiry_loop, args=(cfg, app, stop), daemon=True).start()
    w = cfg["web"]
    logging.info("break-tracker web on %s:%s (reader %s)", w.get("listen", "127.0.0.1"), w.get("port", 8080),
                 w.get("reader"))
    serve(app, host=w.get("listen", "127.0.0.1"), port=int(w.get("port", 8080)), threads=8, ident="bt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
