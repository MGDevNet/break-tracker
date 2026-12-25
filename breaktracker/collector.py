from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

from .metrics import Metrics
from .models import Break
from .pairing import Pairer
from .shifts import ShiftCalendar
from .store import Store

log = logging.getLogger("breaktracker")


class Collector:
    def __init__(self, cfg: dict, source, store: Store, metrics: Metrics):
        self.cfg, self.source, self.store, self.m = cfg, source, store, metrics
        p = cfg["pairing"]
        self.cap = timedelta(minutes=p["cap_minutes"])
        self.limit = timedelta(minutes=p["limit_minutes"])
        self.alert = timedelta(minutes=p["alert_minutes"])
        self.cal = ShiftCalendar.from_config(cfg["shifts"])
        self.pairer = Pairer(self.cal.assign, self.cap, timedelta(seconds=p["debounce_seconds"]))
        self.m.retention_days.set(cfg["retention"]["days"])
        # known readers up front so gauges exist (at 0) before the first scan
        if cfg["source"]["type"] == "mock":
            self.readers: set[str] = {cfg["mock"].get("reader", "DRY Break Room")}
        else:
            self.readers = set(cfg.get("unifi", {}).get("readers") or [])

    def start(self, now: datetime) -> None:
        self.store.apply_schema()
        opens, last = self.store.load_state(now, self.cap + timedelta(hours=12))
        self.pairer.restore(opens, last)
        self.readers |= {b.reader for b in opens}
        log.info("restored %d open breaks, %d recent associates", len(opens), len(last))

    def _account(self, changed: list[Break]) -> None:
        for b in changed:
            self.readers.add(b.reader)
            if b.status == "completed":
                self.m.breaks.labels(b.reader).inc()
                self.m.duration.labels(b.reader).observe(b.duration_s)
                if b.duration_s > self.limit.total_seconds():
                    self.m.breaks_over.labels(b.reader).inc()
            elif b.status == "no_return":
                self.m.no_return.labels(b.reader).inc()

    def _gauges(self, now: datetime) -> None:
        opens = self.pairer.open_breaks()
        for r in self.readers:
            mine = [b for b in opens if b.reader == r]
            self.m.on_break_now.labels(r).set(len(mine))
            self.m.over_limit_now.labels(r).set(sum(now - b.start_ts > self.limit for b in mine))
            self.m.over_alert_now.labels(r).set(sum(now - b.start_ts > self.alert for b in mine))

    def cycle(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        c = self.cfg["collector"]
        cur = self.store.get_meta("cursor")
        since = datetime.fromisoformat(cur) if cur else now - timedelta(minutes=c["initial_lookback_minutes"])
        since -= timedelta(seconds=c["overlap_seconds"])
        try:
            scans = self.source.fetch(since, now)
            new = self.store.insert_scans(scans)
            changed: list[Break] = []
            for s in sorted(new):
                changed += self.pairer.feed(s)
            changed += self.pairer.expire(now)
            self.store.upsert_breaks(changed)
            self.store.set_meta("cursor", now.isoformat())
            self.store.set_meta("heartbeat_collector", datetime.now(timezone.utc).isoformat())
            self.store.commit()
        except Exception:
            self.store.rollback()
            self.m.poll_errors.labels(self.source.name).inc()
            # never include payloads in logs (they may hold names)
            log.exception("poll failed (source=%s)", self.source.name)
            # pairer state may be ahead of the DB now: reload it
            opens, last = self.store.load_state(now, self.cap + timedelta(hours=12))
            self.pairer.restore(opens, last)
            return {"ok": False}
        self.m.scans.labels(self.source.name).inc(len(new))
        self._account(changed)
        self._gauges(now)
        self.m.last_success.labels(self.source.name).set(now.timestamp())
        return {"ok": True, "fetched": len(scans), "new": len(new), "changed": len(changed),
                "on_break": len(self.pairer.open)}

    def run_forever(self) -> None:
        period = float(self.cfg["collector"]["poll_seconds"])
        while True:
            t0 = time.monotonic()
            r = self.cycle()
            if r["ok"] and r["new"]:
                log.info("poll: %d new scans, %d break changes, %d on break", r["new"], r["changed"], r["on_break"])
            time.sleep(max(1.0, period - (time.monotonic() - t0)))
