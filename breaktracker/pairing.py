"""Pair scans into breaks.

Rules (per associate, scans in time order):
  * A scan within `debounce` of the previous scan is a double tap: ignored.
  * No open break  -> the scan is an OUT: open a break.
  * Open break, scan within `cap` of its start -> the scan is an IN: close it (completed).
  * Open break older than `cap` -> that break becomes `no_return`, and the scan
    opens a NEW break (it is treated as an OUT). This self-heals a missed scan:
    parity can be wrong for at most one break.
  * expire(now): open breaks older than `cap` become `no_return`.
  * Scans older than the associate's last processed scan are ignored (out of order).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable

from .models import Break, Scan


class Pairer:
    def __init__(self, shift_fn: Callable, cap: timedelta = timedelta(minutes=60),
                 debounce: timedelta = timedelta(seconds=30)):
        self.shift_fn = shift_fn
        self.cap = cap
        self.debounce = debounce
        self.open: dict[str, Break] = {}
        self.last_scan: dict[str, datetime] = {}
        self.ignored_double = 0
        self.ignored_out_of_order = 0

    def restore(self, open_breaks: list[Break], last_scan: dict[str, datetime]) -> None:
        self.open = {b.associate: b for b in open_breaks}
        self.last_scan = dict(last_scan)

    def feed(self, scan: Scan) -> list[Break]:
        a = scan.associate
        last = self.last_scan.get(a)
        if last is not None:
            if scan.ts < last:
                self.ignored_out_of_order += 1
                return []
            if scan.ts - last < self.debounce:
                self.ignored_double += 1
                return []
        self.last_scan[a] = scan.ts
        changed: list[Break] = []
        ob = self.open.pop(a, None)
        if ob is not None:
            if scan.ts - ob.start_ts <= self.cap:
                ob.end_ts = scan.ts
                ob.status = "completed"
                return [ob]
            ob.status = "no_return"
            changed.append(ob)
        name, sdate = self.shift_fn(scan.ts)
        nb = Break(associate=a, reader=scan.reader, start_ts=scan.ts,
                   shift_name=name, shift_date=sdate)
        self.open[a] = nb
        changed.append(nb)
        return changed

    def expire(self, now: datetime) -> list[Break]:
        changed = []
        for a, b in list(self.open.items()):
            if now - b.start_ts > self.cap:
                b.status = "no_return"
                del self.open[a]
                changed.append(b)
        return changed

    def open_breaks(self) -> list[Break]:
        return sorted(self.open.values(), key=lambda b: b.start_ts)


def pair_scans(scans: list[Scan], now: datetime, shift_fn: Callable,
               cap: timedelta = timedelta(minutes=60),
               debounce: timedelta = timedelta(seconds=30)) -> list[Break]:
    """Pure helper: pair a whole list of scans and return every break (final state)."""
    p = Pairer(shift_fn, cap, debounce)
    out: dict[tuple, Break] = {}
    for s in sorted(scans):
        for b in p.feed(s):
            out[(b.associate, b.start_ts)] = b
    for b in p.expire(now):
        out[(b.associate, b.start_ts)] = b
    return sorted(out.values(), key=lambda b: (b.start_ts, b.associate))
