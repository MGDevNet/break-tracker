"""Mock source: deterministic, realistic TEST data for the DRY night shift.

Night shift ~16:00-03:00 ET, ~40 associates, two breaks each. Durations: mostly
8-12 min, some 12-15, some over 15, ~2-3% missing return scans, a few double taps,
~5% absent per night. Same seed + date always yields the same scans, so polling
overlapping windows is safe (the store de-duplicates).
"""
from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from ..models import Scan

FIRST = ["Ana", "Luis", "Maria", "Jose", "Carmen", "David", "Rosa", "Carlos", "Linda", "Kevin",
         "Sofia", "Miguel", "Tanya", "Andre", "Paula", "Jorge", "Erica", "Marcus", "Yesenia", "Brian",
         "Diana", "Hector", "Keisha", "Pedro", "Laura", "Tyrone", "Gloria", "Ramon", "Nicole", "Victor",
         "Daisy", "Omar", "Brenda", "Felix", "Monica", "Julio", "Tasha", "Ruben", "Irene", "Samuel"]
LAST_INITIAL = "ABCDEFGHJKLMNOPRSTVW"


class MockSource:
    name = "mock"

    def __init__(self, cfg: dict, tz: str = "America/New_York", identity: str = "name"):
        self.n = int(cfg.get("associates", 40))
        self.seed = int(cfg.get("seed", 53024))
        self.reader = cfg.get("reader", "DRY Break Room")
        self.tz = ZoneInfo(tz)
        rng = random.Random(self.seed)
        self.roster = []
        for i in range(self.n):
            first = FIRST[i % len(FIRST)]
            name = f"{first} {rng.choice(LAST_INITIAL)}. (test)"
            emp = f"T{10000 + i}"
            self.roster.append(emp if identity != "name" else name)

    def scans_for_shift(self, d: date) -> list[Scan]:
        rng = random.Random(self.seed * 100003 + d.toordinal())
        out: list[Scan] = []
        for who in self.roster:
            if rng.random() < 0.05:          # absent tonight
                continue
            start = datetime.combine(d, time(16 if rng.random() < 0.7 else 17, 0), self.tz)
            for lo, hi in ((110, 190), (390, 480)):   # minutes after shift start
                out_ts = start + timedelta(minutes=rng.uniform(lo, hi))
                out.append(Scan(out_ts.astimezone(timezone.utc), who, self.reader))
                if rng.random() < 0.04:      # double tap at the reader
                    out.append(Scan((out_ts + timedelta(seconds=rng.uniform(2, 12))).astimezone(timezone.utc), who, self.reader))
                r = rng.random()
                if r < 0.025:                # forgot to scan back in
                    continue
                if r < 0.75:
                    mins = min(12.0, max(7.5, rng.gauss(9.2, 1.1)))
                elif r < 0.91:
                    mins = rng.uniform(12, 15)
                else:
                    mins = rng.uniform(15, 28)
                in_ts = out_ts + timedelta(minutes=mins)
                out.append(Scan(in_ts.astimezone(timezone.utc), who, self.reader))
        return sorted(out)

    def fetch(self, since: datetime, until: datetime) -> list[Scan]:
        d = since.astimezone(self.tz).date() - timedelta(days=1)
        end = until.astimezone(self.tz).date()
        out = []
        while d <= end:
            out.extend(s for s in self.scans_for_shift(d) if since < s.ts <= until)
            d += timedelta(days=1)
        return sorted(out)
