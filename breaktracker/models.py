from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime


@dataclass(frozen=True, order=True)
class Scan:
    """One reader scan. These three fields are ALL we are allowed to keep."""
    ts: datetime          # timezone-aware, UTC
    associate: str        # name OR employee ID (config: collector.identity)
    reader: str           # reader display name


@dataclass
class Break:
    associate: str
    reader: str
    start_ts: datetime
    shift_name: str
    shift_date: date
    end_ts: datetime | None = None
    status: str = "open"  # open | completed | no_return

    @property
    def duration_s(self) -> int | None:
        if self.end_ts is None:
            return None
        return int((self.end_ts - self.start_ts).total_seconds())
