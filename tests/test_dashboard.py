import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import yaml

from breaktracker.pairing import pair_scans
from breaktracker.shifts import ShiftCalendar
from breaktracker.sources.mock import MockSource
from breaktracker.store import Store

ROOT = Path(__file__).resolve().parent.parent
DASH = json.loads((ROOT / "dashboards" / "break-tracker.json").read_text())
NOW = datetime.now(timezone.utc)


def all_panels():
    for p in DASH["panels"]:
        yield p
        yield from p.get("panels", [])


def expand(sql, shift_date):
    frm, to = (NOW - timedelta(days=28)).isoformat(), NOW.isoformat()
    sql = re.sub(r"\$__timeFilter\((\w+)\)", rf"\1 BETWEEN '{frm}' AND '{to}'", sql)
    sql = sql.replace("$shift_date", shift_date).replace("$limit_min", "10").replace("$cap_min", "60")\
        .replace("$allowance_min", "20").replace("$breaks_per_shift", "2")
    assert "$" not in sql, sql
    return sql


def test_dashboard_structure():
    assert DASH["uid"] == "bt-dry-break-room" and DASH["timezone"] == "America/New_York"
    ids = [p["id"] for p in all_panels()]
    assert len(ids) == len(set(ids))
    for p in all_panels():
        g = p["gridPos"]; assert g["x"] + g["w"] <= 24
        for t in p.get("targets", []):
            assert t["datasource"]["uid"] == "break-tracker-pg"
    titles = {p["title"] for p in all_panels()}
    for need in ("On break now", "Per associate (selected shift)", "Shift totals", "Average break length per shift"):
        assert need in titles
    onb = next(p for p in all_panels() if p["title"] == "On break now" and p["type"] == "table")
    ov = onb["fieldConfig"]["overrides"][0]
    assert ov["matcher"]["options"] == "Minutes out"                          # red past 10 (each break alone)
    assert ov["properties"][0]["value"]["steps"][1] == {"color": "red", "value": 10}
    names = {v["name"]: v.get("query") for v in DASH["templating"]["list"]}
    assert names["breaks_per_shift"] == "2" and "allowance_min" not in names
    assert "allowance" not in json.dumps(DASH).lower()


def test_every_query_runs_as_grafana_role(dsn):
    owner, ro = dsn
    st = Store(owner); st.apply_schema()
    src = MockSource({}); cal = ShiftCalendar.from_config({"shift": [{"name": "night", "start": "16:00", "end": "03:00"}]})
    scans = st.insert_scans(src.fetch(NOW - timedelta(days=28), NOW))
    st.upsert_breaks(pair_scans(scans, NOW, cal.assign)); st.commit()
    with psycopg.connect(ro) as c:
        var = DASH["templating"]["list"][0]["query"]
        dates = [r[0] for r in c.execute(var).fetchall()]
        assert len(dates) >= 28
        n = 0
        for p in all_panels():
            for t in p.get("targets", []):
                rows = c.execute(expand(t["rawSql"], dates[1])).fetchall()
                n += 1
                if t.get("format") == "time_series":
                    assert len(rows) >= 27, p["title"]
        alert = yaml.safe_load((ROOT / "deploy/grafana/alerting-break-tracker.yaml").read_text())
        rule = alert["groups"][0]["rules"][0]
        assert rule["isPaused"] is True
        c.execute(rule["data"][0]["model"]["rawSql"]).fetchone()
        print(f"\n{n} panel queries + variable + alert query OK as bt_grafana; shift dates {dates[-1]}..{dates[0]}")


def test_provisioning_yaml():
    ds = yaml.safe_load((ROOT / "deploy/grafana/datasource-break-tracker.yaml").read_text())["datasources"][0]
    assert ds["uid"] == "break-tracker-pg" and ds["orgId"] == 1
    prov = yaml.safe_load((ROOT / "deploy/grafana/dashboards-break-tracker.yaml").read_text())["providers"][0]
    assert prov["folder"] == "Break Tracker" and prov["orgId"] == 1
    # Grafana 13 browse view recurses forever if a dashboard uid equals its folder uid
    assert DASH["uid"] != prov["folderUid"]
