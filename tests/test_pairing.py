from datetime import date, datetime, timedelta, timezone

from breaktracker.models import Scan
from breaktracker.pairing import Pairer, pair_scans
from breaktracker.shifts import ShiftCalendar, Shift
from datetime import time

CAL = ShiftCalendar([Shift("night", time(16), time(3), timedelta(minutes=60))])
T0 = datetime(2026, 11, 19, 23, 0, tzinfo=timezone.utc)  # 18:00 ET
R = "DRY Break Room"


def s(a, minutes, sec=0):
    return Scan(T0 + timedelta(minutes=minutes, seconds=sec), a, R)


def run(scans, now_min):
    return pair_scans(scans, T0 + timedelta(minutes=now_min), CAL.assign)


def test_out_in_pairs_into_completed_break():
    [b] = run([s("ana", 0), s("ana", 10, 30)], 30)
    assert b.status == "completed" and b.duration_s == 630
    assert (b.shift_name, b.shift_date) == ("night", date(2026, 11, 19))


def test_open_break_within_cap_is_on_break():
    [b] = run([s("ana", 0)], 59)
    assert b.status == "open" and b.end_ts is None


def test_open_break_past_cap_is_no_return():
    [b] = run([s("ana", 0)], 61)
    assert b.status == "no_return"


def test_scan_after_cap_flags_no_return_and_starts_new_break():
    bs = run([s("ana", 0), s("ana", 75), s("ana", 84)], 90)
    assert [x.status for x in bs] == ["no_return", "completed"]
    assert bs[1].duration_s == 9 * 60


def test_double_tap_is_ignored():
    p = Pairer(CAL.assign)
    p.feed(s("ana", 0)); assert p.feed(s("ana", 0, 8)) == []
    [b] = p.feed(s("ana", 11))
    assert b.status == "completed" and b.duration_s == 660 and p.ignored_double == 1


def test_out_of_order_scan_ignored():
    p = Pairer(CAL.assign)
    p.feed(s("ana", 5)); assert p.feed(s("ana", 1)) == [] and p.ignored_out_of_order == 1


def test_people_are_independent():
    bs = run([s("ana", 0), s("luis", 2), s("ana", 9), s("luis", 18)], 30)
    d = {b.associate: b.duration_s for b in bs}
    assert d == {"ana": 540, "luis": 960}


def test_two_breaks_same_shift():
    bs = run([s("ana", 0), s("ana", 10), s("ana", 300), s("ana", 312)], 400)
    assert [b.duration_s for b in bs] == [600, 720]


def test_restore_continues_open_break():
    p = Pairer(CAL.assign); p.feed(s("ana", 0))
    q = Pairer(CAL.assign); q.restore(p.open_breaks(), dict(p.last_scan))
    [b] = q.feed(s("ana", 12)); assert b.status == "completed" and b.duration_s == 720


def test_shift_assignment_overnight_and_grace():
    et = lambda h, m=0, d=19: datetime(2026, 11, d, h, m) .replace(tzinfo=CAL.tz)
    assert CAL.assign(et(16)) == ("night", date(2026, 11, 19))
    assert CAL.assign(et(23, 59)) == ("night", date(2026, 11, 19))
    assert CAL.assign(et(2, 30, 20)) == ("night", date(2026, 11, 19))
    assert CAL.assign(et(3, 45, 20)) == ("night", date(2026, 11, 19))   # grace
    assert CAL.assign(et(12, 0, 20)) == ("other", date(2026, 11, 20))
