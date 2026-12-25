#!/usr/bin/env python3
"""Generate dashboards/break-tracker.json (run after editing; tests check the output)."""
import json
from pathlib import Path

DS = {"type": "grafana-postgresql-datasource", "uid": "break-tracker-pg"}
OPEN_NOW = "status = 'open' AND start_ts > now() - make_interval(mins => $cap_min)"
_id = [0]


def nid():
    _id[0] += 1
    return _id[0]


def q(sql, fmt="table", ref="A"):
    return {"refId": ref, "datasource": DS, "format": fmt, "rawQuery": True, "editorMode": "code", "rawSql": sql}


def row(title, y):
    return {"type": "row", "title": title, "id": nid(), "collapsed": False, "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": []}


def thresholds(*steps):
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for c, v in steps]}


def stat(title, sql, x, y, w=4, unit="none", th=None, desc="", decimals=None):
    d = {"unit": unit, "color": {"mode": "thresholds"},
         "thresholds": th or thresholds(("text", None))}
    if decimals is not None:
        d["decimals"] = decimals
    return {"type": "stat", "title": title, "id": nid(), "datasource": DS, "description": desc,
            "gridPos": {"h": 5, "w": w, "x": x, "y": y}, "targets": [q(sql)],
            "fieldConfig": {"defaults": d, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": ""}, "colorMode": "value",
                        "graphMode": "none", "textMode": "value"}}


def red_col(name, limit=10):
    return {"matcher": {"id": "byName", "options": name}, "properties": [
        {"id": "thresholds", "value": thresholds(("green", None), ("red", limit))},
        {"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "basic"}}]}


def table(title, sql, x, y, w, h, overrides=(), desc="", sort=None):
    p = {"type": "table", "title": title, "id": nid(), "datasource": DS, "description": desc,
         "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": [q(sql)],
         "fieldConfig": {"defaults": {"custom": {"align": "auto"}}, "overrides": list(overrides)},
         "options": {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}}}
    if sort:
        p["options"]["sortBy"] = [{"displayName": sort, "desc": True}]
    return p


def ts(title, sql, x, y, w, h, unit="none", desc="", draw="line", overrides=()):
    return {"type": "timeseries", "title": title, "id": nid(), "datasource": DS, "description": desc,
            "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": [q(sql, fmt="time_series")],
            "fieldConfig": {"defaults": {"unit": unit, "custom": {"drawStyle": draw, "lineWidth": 2, "fillOpacity": 10 if draw == "line" else 70, "showPoints": "always", "spanNulls": False}}, "overrides": list(overrides)},
            "options": {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}}}


SHIFT = "shift_date = '$shift_date'::date"
# The limit is counted per associate per WORKDAY (shift_date), whatever shift the scans fall in (IT 11-20,
# rules.limit_scope = "day" in the app). Rule (IT 11-20, final): $breaks_per_shift SEPARATE breaks of $limit_min min per person per shift, no carry-over.
# Excess of one break = duration - $limit_min min, or the whole break if it is a 3rd+ break.
PERSON = "coalesce(associate_id::text, associate)"


def BN(where):
    """Breaks with their number in the shift (bn) and their excess seconds (completed breaks only)."""
    return f"""(SELECT *, CASE WHEN status <> 'completed' THEN 0
                         WHEN bn > $breaks_per_shift THEN duration_s
                         ELSE greatest(duration_s - $limit_min * 60, 0) END AS excess_s
     FROM (SELECT *, row_number() OVER (PARTITION BY shift_date, {PERSON} ORDER BY start_ts) AS bn
           FROM bt_break WHERE {where}) n)"""


def PP(where):
    """One row per person per shift."""
    return f"""(SELECT shift_date, string_agg(DISTINCT shift_name, ', ') AS shift_name, {PERSON} AS who, max(associate) AS associate,
            count(*) AS breaks,
            string_agg(CASE WHEN status = 'completed' THEN round(duration_s / 60.0, 1)::text ELSE status END, ', ' ORDER BY start_ts) AS break_list,
            count(*) FILTER (WHERE status = 'completed' AND duration_s > $limit_min * 60) AS over10,
            sum(excess_s) AS excess_s,
            greatest(count(*) - $breaks_per_shift, 0) AS extra,
            count(*) FILTER (WHERE status = 'no_return') AS no_return,
            count(*) FILTER (WHERE out_method = 'manual') + count(*) FILTER (WHERE in_method = 'manual') AS manual
     FROM {BN(where)} b GROUP BY shift_date, {PERSON})"""


FLAGGED = "(over10 > 0 OR extra > 0)"
MIN = "duration_s / 60.0"
OVER = "duration_s > $limit_min * 60"

# shift date -> a timestamp at 16:00 ET for time-series panels
SHIFT_TIME = "(shift_date + time '16:00') AT TIME ZONE 'America/New_York'"

panels = []
y = 0
panels.append(row("On break now (live, refreshes every 30 s)", y)); y += 1
panels.append(stat("On break now", f"SELECT count(*) AS \"On break\" FROM bt_break WHERE {OPEN_NOW}", 0, y,
                   desc="Scanned out, no return scan yet, less than $cap_min min ago."))
panels.append(stat("Over limit right now", f"""SELECT count(*) AS "Over limit" FROM {BN("status = 'open' AND start_ts > now() - make_interval(mins => $cap_min)")} b
WHERE bn > $breaks_per_shift OR start_ts < now() - make_interval(mins => $limit_min)""", 0, y + 5,
                   th=thresholds(("green", None), ("red", 1)),
                   desc="On break now and past $limit_min min, or on a 3rd+ break."))
panels.append(table("On break now", f"""SELECT b.associate AS "Associate",
       (SELECT count(*) FROM bt_break x WHERE x.shift_date = b.shift_date
          AND coalesce(x.associate_id::text, x.associate) = coalesce(b.associate_id::text, b.associate)
          AND x.start_ts <= b.start_ts) AS "Break #",
       b.start_ts AS "Out since",
       round((extract(epoch FROM now() - b.start_ts) / 60.0)::numeric, 1) AS "Minutes out"
FROM bt_break b WHERE b.{OPEN_NOW.replace("start_ts", "b.start_ts")}
ORDER BY b.start_ts""", 4, y, 12, 10, overrides=[red_col("Minutes out"), red_col("Break #", 3)],
    desc="Red past $limit_min min, or on a 3rd+ break. Each break stands alone (no carry-over). After $cap_min min without a return scan the break moves to 'No return scan'."))
panels.append(table("No return scan (selected shift)", f"""SELECT associate AS "Associate", start_ts AS "Out at"
FROM bt_break WHERE status = 'no_return' AND {SHIFT} ORDER BY start_ts""", 16, y, 8, 10,
    desc="Scanned out and never scanned back within $cap_min minutes (forgot to scan, or used another door)."))
y += 10

panels.append(row("Shift $shift_date (pick the date at the top; $breaks_per_shift separate breaks of $limit_min min per person)", y)); y += 1
panels.append(stat("Breaks", f"SELECT count(*) FROM bt_break WHERE {SHIFT} AND status = 'completed'", 0, y))
panels.append(stat("Average length", f"SELECT avg({MIN}) FROM bt_break WHERE {SHIFT} AND status = 'completed'", 4, y,
                   unit="m", decimals=1, th=thresholds(("green", None), ("orange", 10))))
panels.append(stat("Breaks over 10 min", f"SELECT count(*) FROM bt_break WHERE {SHIFT} AND status = 'completed' AND duration_s > $limit_min * 60", 8, y,
                   th=thresholds(("green", None), ("red", 1)), desc="Each break is limited to $limit_min min on its own."))
panels.append(stat("No return scan", f"SELECT count(*) FROM bt_break WHERE {SHIFT} AND status = 'no_return'", 12, y,
                   th=thresholds(("green", None), ("orange", 1))))
panels.append(stat("Associates scanned", f"SELECT count(DISTINCT associate) FROM bt_break WHERE {SHIFT}", 16, y))
panels.append(stat("Longest break", f"SELECT max({MIN}) FROM bt_break WHERE {SHIFT} AND status = 'completed'", 20, y,
                   unit="m", decimals=1, th=thresholds(("green", None), ("red", 15))))
y += 5
panels.append(table("Per associate (selected shift)", f"""SELECT associate AS "Associate", shift_name AS "Shift",
       breaks AS "Breaks",
       break_list AS "Minutes per break",
       over10 AS "Breaks over 10",
       round(excess_s / 60.0, 1) AS "Minutes over",
       extra AS "Extra breaks",
       no_return AS "No return scan",
       manual AS "Manual entries"
FROM {PP(SHIFT)} pp
ORDER BY "Minutes over" DESC, "Extra breaks" DESC, "Breaks over 10" DESC, associate""", 0, y, 16, 12,
    overrides=[red_col("Breaks over 10", 1), red_col("Minutes over", 0.01), red_col("Extra breaks", 1), red_col("No return scan", 1)],
    desc="$breaks_per_shift separate breaks of $limit_min min. Minutes over = each break's minutes past $limit_min, plus any 3rd+ break in full."))
panels.append({**table("Break length (selected shift)", f"""SELECT b.label AS "Length", count(x.duration_s) AS "Breaks"
FROM (VALUES (1,'< 8 min',0,480),(2,'8-10 min',480,600),(3,'10-12 min',600,720),(4,'12-15 min',720,900),(5,'15-20 min',900,1200),(6,'20+ min',1200,1000000)) AS b(o,label,lo,hi)
LEFT JOIN bt_break x ON x.duration_s >= b.lo AND x.duration_s < b.hi AND x.status = 'completed' AND x.{SHIFT}
GROUP BY b.o, b.label ORDER BY b.o""", 16, y, 8, 12), "type": "barchart",
    "options": {"xField": "Length", "orientation": "vertical", "showValue": "auto", "legend": {"showLegend": False}}})
y += 12

panels.append(row("Per shift (selected time range)", y)); y += 1
panels.append(table("Shift totals", f"""SELECT shift_date AS "Workday",
       count(*) AS "Associates",
       sum(breaks) AS "Breaks",
       sum(over10) AS "Breaks over 10",
       count(*) FILTER (WHERE {FLAGGED}) AS "People over limit",
       round(100.0 * count(*) FILTER (WHERE {FLAGGED}) / NULLIF(count(*), 0), 1) AS "% people over limit",
       sum(extra) AS "Extra breaks",
       round(sum(excess_s) / 60.0, 1) AS "Minutes over",
       sum(no_return) AS "No return scan",
       sum(manual) AS "Manual entries"
FROM {PP("$__timeFilter(start_ts)")} pp
GROUP BY shift_date ORDER BY shift_date DESC""", 0, y, 24, 10,
    overrides=[red_col("People over limit", 1), red_col("Breaks over 10", 1), red_col("Extra breaks", 1)]))
y += 10

panels.append(row("Pilot history (4 weeks by default; change the time range for more)", y)); y += 1
panels.append(ts("Average break length per shift", f"""SELECT {SHIFT_TIME} AS time,
       avg({MIN}) FILTER (WHERE status = 'completed') AS "Avg min",
       percentile_cont(0.9) WITHIN GROUP (ORDER BY {MIN}) FILTER (WHERE status = 'completed') AS "90th pct min"
FROM bt_break WHERE $__timeFilter(start_ts)
GROUP BY shift_date ORDER BY 1""", 0, y, 12, 9, unit="m"))
panels.append(ts("Breaks over 10, extra breaks and no-return per shift", f"""SELECT (shift_date + time '16:00') AT TIME ZONE 'America/New_York' AS time,
       sum(over10) AS "Breaks over 10",
       sum(extra) AS "Extra breaks",
       sum(no_return) AS "No return scan"
FROM {PP("$__timeFilter(start_ts)")} pp
GROUP BY shift_date ORDER BY 1""", 12, y, 12, 9, draw="bars"))
y += 9
panels.append(ts("% of people over the limit per shift", f"""SELECT (shift_date + time '16:00') AT TIME ZONE 'America/New_York' AS time,
       100.0 * count(*) FILTER (WHERE {FLAGGED}) / NULLIF(count(*), 0) AS "% people over limit"
FROM {PP("$__timeFilter(start_ts)")} pp
GROUP BY shift_date ORDER BY 1""", 0, y, 24, 8, unit="percent"))

dash = {
    "uid": "bt-dry-break-room", "title": "Break Tracker - DRY break room",
    "description": "TICKET fingerprint break-tracking pilot. Restricted: IT, HR, Ops. Data: associate, scan time, reader only.",
    "tags": ["break-tracker", "site", "TICKET"], "timezone": "America/New_York",
    "time": {"from": "now-28d", "to": "now"}, "refresh": "30s", "schemaVersion": 39,
    "editable": False, "graphTooltip": 1, "links": [],
    "templating": {"list": [
        {"name": "shift_date", "label": "Shift date", "type": "query", "datasource": DS,
         "query": "SELECT DISTINCT shift_date::text FROM bt_break ORDER BY 1 DESC LIMIT 120",
         "definition": "SELECT DISTINCT shift_date::text FROM bt_break ORDER BY 1 DESC LIMIT 120",
         "refresh": 2, "sort": 0, "includeAll": False, "multi": False, "current": {}},
        {"name": "limit_min", "type": "constant", "query": "10", "hide": 2, "label": "Break limit (min)"},
        {"name": "cap_min", "type": "constant", "query": "60", "hide": 2, "label": "No-return cap (min)"},
        {"name": "breaks_per_shift", "type": "constant", "query": "2", "hide": 2, "label": "Breaks per shift"},
    ]},
    "annotations": {"list": []},
    "panels": panels,
}
out = Path(__file__).resolve().parent.parent / "dashboards" / "break-tracker.json"
out.write_text(json.dumps(dash, indent=2) + "\n")
print(f"wrote {out} ({len(panels)} panels)")
