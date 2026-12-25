"""Assign a timestamp to a named shift and a shift date (the date the shift STARTED)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Shift:
    name: str
    start: time
    end: time
    grace: timedelta = timedelta(minutes=60)  # late scans after shift end still count


class ShiftCalendar:
    def __init__(self, shifts: list[Shift], tz: str = "America/New_York"):
        self.shifts = shifts
        self.tz = ZoneInfo(tz)

    @classmethod
    def from_config(cls, cfg: dict) -> "ShiftCalendar":
        shifts = []
        for s in cfg.get("shift", []):
            shifts.append(Shift(
                name=s["name"],
                start=time.fromisoformat(s["start"]),
                end=time.fromisoformat(s["end"]),
                grace=timedelta(minutes=int(s.get("grace_minutes", 60))),
            ))
        return cls(shifts, cfg.get("timezone", "America/New_York"))

    def assign(self, ts: datetime) -> tuple[str, date]:
        local = ts.astimezone(self.tz).replace(tzinfo=None)
        d = local.date()
        for s in self.shifts:
            for d0 in (d, d - timedelta(days=1)):
                start = datetime.combine(d0, s.start)
                end_day = d0 if s.start < s.end else d0 + timedelta(days=1)
                end = datetime.combine(end_day, s.end) + s.grace
                if start <= local < end:
                    return s.name, d0
        return "other", d

    def names(self) -> list[str]:
        return [s.name for s in self.shifts]

    def latest_start(self, name: str, now: datetime) -> date | None:
        """Date of the most recent start of shift `name` at or before `now` (its shift_date)."""
        s = next((x for x in self.shifts if x.name == name), None)
        if s is None:
            return None
        local = now.astimezone(self.tz).replace(tzinfo=None)
        d = local.date()
        return d if datetime.combine(d, s.start) <= local else d - timedelta(days=1)
