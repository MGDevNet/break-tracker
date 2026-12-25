"""CLI:  python -m breaktracker [-c config.toml] <command>

  run            collector loop (systemd service)
  once [--now ISO]  one poll cycle, print result (testing)
  purge          delete scans/breaks older than retention.days (systemd timer)
  seed-history --days N   MOCK ONLY: pair N past days of mock scans into the store
  init-schema    create/upgrade tables
  probe [--minutes N]     UniFi only: print the redacted key structure of recent log hits
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timedelta, timezone

from . import config as config_mod
from .collector import Collector
from .metrics import Metrics
from .pairing import pair_scans
from .shifts import ShiftCalendar
from .sources import make_source
from .store import Store


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="breaktracker")
    ap.add_argument("-c", "--config")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    o = sub.add_parser("once"); o.add_argument("--now")
    sub.add_parser("purge")
    sub.add_parser("init-schema")
    sh = sub.add_parser("seed-history"); sh.add_argument("--days", type=int, default=28)
    pr = sub.add_parser("probe"); pr.add_argument("--minutes", type=int, default=60)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    cfg = config_mod.load(a.config)
    now = datetime.now(timezone.utc)

    if a.cmd == "probe":
        from .sources.unifi import UnifiSource, redact_structure
        src = UnifiSource(cfg["unifi"], cfg["collector"]["identity"])
        hits = src.fetch_raw(now - timedelta(minutes=a.minutes), now)
        print(f"{len(hits)} hits; parsed as scans: {sum(1 for h in hits if src.parse_hit(h))}")
        seen = set()
        for h in hits:
            s = json.dumps(redact_structure(h), sort_keys=True)
            if s not in seen:
                seen.add(s); print(s)
        return 0

    from .store import EncodingError
    try:
        store = Store(cfg["store"]["dsn"])
    except EncodingError as e:
        logging.error("REFUSING TO START: %s", e)
        return 3
    if a.cmd == "init-schema":
        store.apply_schema(); print("schema ok"); return 0
    if a.cmd == "purge":
        store.apply_schema()
        s, b = store.purge(int(cfg["retention"]["days"]), now)
        print(f"purge: retention {cfg['retention']['days']} days, deleted {s} scans, {b} breaks"); return 0
    if a.cmd == "seed-history":
        if cfg["source"]["type"] != "mock":
            print("seed-history is for the mock source only", file=sys.stderr); return 2
        store.apply_schema()
        src = make_source(cfg)
        cal = ShiftCalendar.from_config(cfg["shifts"])
        p = cfg["pairing"]
        start = now - timedelta(days=a.days)
        scans = src.fetch(start, now)
        new = store.insert_scans(scans)
        breaks = pair_scans(new, now, cal.assign, timedelta(minutes=p["cap_minutes"]),
                            timedelta(seconds=p["debounce_seconds"]))
        store.upsert_breaks(breaks)
        store.set_meta("cursor", now.isoformat())
        store.commit()
        print(f"seeded {len(new)} scans -> {len(breaks)} breaks over {a.days} days"); return 0

    src = make_source(cfg)
    m = Metrics()
    col = Collector(cfg, src, store, m)
    if a.cmd == "once":
        t = datetime.fromisoformat(a.now) if a.now else now
        col.start(t)
        print(json.dumps(col.cycle(t)))
        return 0
    from .web.__main__ import guard_single_writer
    guard_single_writer(cfg["store"]["dsn"], "heartbeat_collector", "heartbeat_web", now)
    from prometheus_client import start_http_server
    start_http_server(int(cfg["metrics"]["port"]), cfg["metrics"]["listen"], registry=m.registry)
    col.start(now)
    logging.info("break-tracker up: source=%s metrics=%s:%s", src.name, cfg["metrics"]["listen"], cfg["metrics"]["port"])
    col.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
