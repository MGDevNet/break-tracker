import json
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from breaktracker.pairing import pair_scans
from breaktracker.shifts import ShiftCalendar
from breaktracker.sources.mock import MockSource
from breaktracker.sources.unifi import UnifiSource, redact_structure

FIX = Path(__file__).parent / "fixtures" / "unifi_logs_ASSUMED.json"
NOW = datetime(2026, 11, 19, 22, 0, tzinfo=timezone.utc)
ET = ZoneInfo("America/New_York")


def test_mock_is_realistic_night_shift():
    src = MockSource({"associates": 40, "seed": 53024})
    scans = src.fetch(NOW - timedelta(days=28), NOW)
    assert 35 <= len({s.associate for s in scans}) <= 40
    for x in scans:
        h = x.ts.astimezone(ET).hour
        assert h >= 16 or h < 4, x
    cal = ShiftCalendar.from_config({"shift": [{"name": "night", "start": "16:00", "end": "03:00"}]})
    bs = pair_scans(scans, NOW, cal.assign)
    done = [b.duration_s / 60 for b in bs if b.status == "completed"]
    over15 = sum(d > 15 for d in done) / len(done)
    nr = sum(b.status == "no_return" for b in bs) / len(bs)
    print(f"mock 28d: {len(scans)} scans, {len(bs)} breaks, median {statistics.median(done):.1f} min, "
          f">10 {sum(d > 10 for d in done) / len(done):.0%}, >15 {over15:.0%}, no-return {nr:.1%}")
    assert 8.5 <= statistics.median(done) <= 10.5
    assert 0.03 <= over15 <= 0.15
    assert 0.01 <= nr <= 0.05
    assert {b.shift_name for b in bs} == {"night"}


def test_mock_windows_are_consistent():
    src = MockSource({})
    full = src.fetch(NOW - timedelta(hours=30), NOW)
    parts, t = [], NOW - timedelta(hours=30)
    while t < NOW:
        parts += src.fetch(t, min(NOW, t + timedelta(seconds=30))); t += timedelta(seconds=30)
    assert sorted(parts) == full


def test_unifi_parser_keeps_only_three_fields():
    hits = json.loads(FIX.read_text())["data"]["hits"]
    src = UnifiSource({"readers": ["DRY Break Room"]})
    scans = [src.parse_hit(h) for h in hits]
    good = [x for x in scans if x]
    assert len(good) == 2                      # admin event + other reader dropped
    assert set(good[0].__dataclass_fields__) == {"ts", "associate", "reader"}
    assert good[0].associate == "Test Person A" and good[0].reader == "DRY Break Room"
    assert good[0].ts == datetime(2026, 11, 19, 21, 0, tzinfo=timezone.utc)
    idsrc = UnifiSource({"readers": ["DRY Break Room"]}, identity="id")
    assert idsrc.parse_hit(hits[0]).associate == "EMP-0001"


def test_probe_redaction_hides_names():
    hits = json.loads(FIX.read_text())["data"]["hits"]
    out = json.dumps(redact_structure(hits[0]))
    assert "Test Person A" not in out and "EMP-0001" not in out and "DRY Break Room" not in out
    assert '"type": "user"' in out
