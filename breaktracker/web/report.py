"""Daily Break Tracker report (B17): one self-contained static HTML page per workday.

`python3 -m breaktracker.web daily-report [--date YYYY-MM-DD]` writes
  <reports.dir>/YYYY-MM-DD.html   the report (inline CSS/JS, no external URL, prints well, phone-friendly)
  <reports.dir>/YYYY-MM-DD.json   headline numbers for the /reports index (no names)
  <reports.dir>/index.html        static list of days (offline browsing)
Re-running overwrites (atomic replace). Files older than reports.keep_days (default retention.days) are purged.

HR data: the HTML holds associate names and who went over. It is served ONLY by the app behind login
(/reports, roles in [reports] roles), never on the open :8080 reports site of monitor-metrics.
Logs carry counts and dates only, never names.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from . import service as svc

log = logging.getLogger("breaktracker.report")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
APP_BAR = "<!--bt-app-bar-->"
DEFAULTS = {"dir": "/var/lib/break-tracker/reports", "roles": ["admin", "supervisor"], "keep_days": 0,
            "repeat_days": 7, "repeat_min_days": 2, "manual_lead_threshold": 15, "undo_lead_threshold": 3,
            "test_names": ["Test Person"], "short_break_seconds": 60}


def settings(cfg: dict) -> dict:
    s = dict(DEFAULTS)
    s.update(cfg.get("reports", {}) or {})
    if not int(s.get("keep_days") or 0):
        s["keep_days"] = int(cfg["retention"]["days"])
    return s


def default_day(rules: svc.Rules, now: datetime) -> date:
    """The workday that just ended (03:30 run on 11-24 -> 11-23)."""
    return svc.current_shift_date(rules, now) - timedelta(days=1)


def workday_window(rules: svc.Rules, d: date) -> tuple[datetime, datetime]:
    """Local start of the workday (earliest shift start, 03:00) and +24 h, as aware datetimes."""
    starts = [s.start for s in rules.cal.shifts] or [time(0, 0)]
    t0 = min(starts)
    ws = datetime.combine(d, t0, tzinfo=rules.cal.tz)
    we = datetime.combine(d + timedelta(days=1), t0, tzinfo=rules.cal.tz)
    return ws, we


# ------------------------------------------------------------------ data
@dataclass
class BreakRow:
    id: int
    aid: object
    name: str
    emp: str | None
    shift: str
    no: int
    start: datetime
    end: datetime | None
    state: str              # completed | no_return | open (still running at report time)
    dur_s: int | None
    over_s: int
    extra: bool
    out_method: str
    in_method: str | None
    out_by: str | None
    in_by: str | None


def _breaks(conn, rules: svc.Rules, d0: date, d1: date, now: datetime) -> list[BreakRow]:
    rows = conn.execute("""
        SELECT b.*, a.employee_id, a.first_name, a.last_name,
               row_number() OVER (PARTITION BY coalesce(b.associate_id::text, b.associate), b.shift_date,
                                  CASE WHEN %s THEN b.shift_name END ORDER BY b.start_ts) AS bn,
               (SELECT u.username FROM bt_scan s JOIN bt_user u ON u.id = s.entered_by
                 WHERE s.associate_id = b.associate_id AND s.ts = b.start_ts LIMIT 1) AS out_by,
               (SELECT u.username FROM bt_scan s JOIN bt_user u ON u.id = s.entered_by
                 WHERE s.associate_id = b.associate_id AND s.ts = b.end_ts LIMIT 1) AS in_by
        FROM bt_break b LEFT JOIN bt_associate a ON a.id = b.associate_id
        WHERE b.shift_date BETWEEN %s AND %s ORDER BY b.start_ts""",
                        (rules.limit_scope == "shift", d0, d1)).fetchall()
    out = []
    for r in rows:
        state = r["status"]
        if state == "open" and now - r["start_ts"] > rules.cap:
            state = "no_return"
        dur = r["duration_s"] if state == "completed" else None
        no = int(r["bn"])
        name = f"{r['first_name']} {r['last_name']}" if r["first_name"] else r["associate"]
        out.append(BreakRow(r["id"], r["associate_id"] or r["associate"], name, r["employee_id"], r["shift_name"], no,
                            r["start_ts"], r["end_ts"], state, dur,
                            rules.excess(no, dur) if dur is not None else 0, no > rules.breaks_per_shift,
                            r["out_method"], r["in_method"], r["out_by"], r["in_by"]))
        out[-1].shift_date = r["shift_date"]  # type: ignore[attr-defined]
    return out


def _over_people(brs: list[BreakRow]) -> dict:
    """aid -> minutes over (s) for people over the limit: any break over 10, or an extra (3rd+) break."""
    out: dict = {}
    for b in brs:
        if b.over_s > 0 or b.extra:
            out[b.aid] = out.get(b.aid, 0) + b.over_s
    return out


# ------------------------------------------------------------------ test-like data + corrections (IT 11-23: show ALL, tag test)
def is_test_name(name: str, st: dict) -> bool:
    n = svc.norm_name(name or "")
    return n.endswith("(test)") or n in {svc.norm_name(x) for x in st.get("test_names", [])}


def first_day(conn, rules: svc.Rules) -> date | None:
    """Earliest workday with any row in bt_scan / bt_break / bt_event / bt_audit (for the full backfill)."""
    r = conn.execute("""SELECT (SELECT min(ts) FROM bt_scan) AS s, (SELECT min(start_ts) FROM bt_break) AS b,
                               (SELECT min(shift_date) FROM bt_break) AS bd, (SELECT min(ts) FROM bt_event) AS e,
                               (SELECT min(shift_date) FROM bt_event) AS ed, (SELECT min(ts) FROM bt_audit) AS a,
                               (SELECT min(shift_date) FROM bt_audit) AS ad""").fetchone()
    conn.commit()
    days = [rules.cal.assign(r[k])[1] for k in ("s", "b", "e", "a") if r[k] is not None]
    days += [r[k] for k in ("bd", "ed", "ad") if r[k] is not None]
    return min(days) if days else None


def _ts(v):
    if v is None or isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except ValueError:
        return None


def audit_rows(conn, rules: svc.Rules, d0: date, d1: date) -> list[dict]:
    """Undo / undo-add / admin delete, edit, close in the workdays d0..d1, with what was removed or changed."""
    ws, _ = workday_window(rules, d0)
    _, we = workday_window(rules, d1)
    rows = conn.execute("""SELECT a.*, u.username AS actor, s.first_name || ' ' || s.last_name AS cur_name
                           FROM bt_audit a LEFT JOIN bt_user u ON u.id = a.actor_id
                           LEFT JOIN bt_associate s ON s.id = a.associate_id
                           WHERE a.shift_date BETWEEN %s AND %s OR (a.shift_date IS NULL AND a.ts >= %s AND a.ts < %s)
                           ORDER BY a.ts""", (d0, d1, ws, we)).fetchall()
    conn.commit()
    tz = rules.cal.tz
    hm = lambda t: _ts(t).astimezone(tz).strftime("%-I:%M %p") if _ts(t) else "?"  # noqa: E731
    out = []
    for r in rows:
        old, new = r["old"] or {}, r["new"] or {}
        name = r["cur_name"]
        removed = None
        if r["action"] == "undo":
            cb, ub, sc = old.get("created_break"), old.get("updated_breaks") or [], old.get("scan") or {}
            name = name or (cb or {}).get("associate") or sc.get("associate")
            if cb:
                removed = cb
                detail = f"undid the OUT at {hm(cb.get('start_ts'))} (break removed)"
            elif ub:
                detail = f"undid the return at {hm(sc.get('ts'))} (break reopened)"
            else:
                detail = f"undid the scan at {hm(sc.get('ts'))}"
        elif r["action"] == "delete_break":
            b = old.get("break") or {}
            name = name or b.get("associate")
            removed = b
            dur = b.get("duration_s")
            detail = (f"deleted the break {hm(b.get('start_ts'))}-{hm(b.get('end_ts')) if b.get('end_ts') else '(no end)'}"
                      + (f" ({_mmss(dur)})" if dur is not None else ""))
        elif r["action"] == "edit_break":
            detail = (f"edited: start {hm(old.get('start_ts'))} -> {hm(new.get('start_ts'))}"
                      + (f", end {hm(old.get('end_ts'))} -> {hm(new.get('end_ts'))}" if old.get("end_ts") or new.get("end_ts") else "")
                      + (f", {_mmss(old.get('duration_s'))} -> {_mmss(new.get('duration_s'))}" if new.get("duration_s") is not None else ""))
        elif r["action"] == "close_break":
            detail = f"closed at {hm(new.get('end_ts'))} ({_mmss(new.get('duration_s'))}); was {old.get('status', '?').replace('_', ' ')}"
        else:   # undo_add_associate
            name = name or f"{old.get('first_name', '')} {old.get('last_name', '')}".strip()
            detail = "removed an associate just added at the kiosk"
        day = r["shift_date"] or rules.cal.assign(r["ts"])[1]
        out.append({"id": r["id"], "day": day, "ts": r["ts"], "action": r["action"], "actor": r["actor"] or "?",
                    "reason": r["reason"] or "", "name": name or "?", "associate_id": r["associate_id"],
                    "break_id": r["break_id"], "detail": detail, "removed": removed,
                    "reopened": [x.get("id") for x in (old.get("updated_breaks") or [])] if r["action"] == "undo" else []})
    return out


ACTION_LABEL = {"undo": "undone", "delete_break": "deleted", "edit_break": "corrected", "close_break": "closed by admin",
                "undo_add_associate": "add undone"}


def break_flags(b: "BreakRow", rules: svc.Rules, st: dict, fixes: dict) -> list[tuple[str, str]]:
    lim = int(rules.limit.total_seconds())
    f = []
    if b.dur_s is not None and b.dur_s > lim:
        f.append(("crit", f"over {lim // 60}"))
    if b.extra:
        f.append(("crit", "3rd break"))
    if b.state == "no_return":
        f.append(("warn", "no return"))
    if b.state == "open":
        f.append(("off", "still out"))
    if is_test_name(b.name, st):
        f.append(("test", "test"))
    if b.dur_s is not None and b.dur_s < int(st["short_break_seconds"]):
        f.append(("test", f"under {int(st['short_break_seconds'])} s"))
    for a in fixes.get(b.id, []):
        f.append(("fix", f"{ACTION_LABEL.get(a['action'], a['action'])} by {a['actor']}"))
    return f


def fixes_by_break(audit: list[dict]) -> dict:
    out: dict = {}
    for a in audit:
        if a["action"] in ("edit_break", "close_break") and a["break_id"]:
            out.setdefault(a["break_id"], []).append(a)
        for bid in a["reopened"]:
            out.setdefault(bid, []).append({**a, "action": "undo"})
    return out


def history(conn, rules: svc.Rules, cfg: dict, d0: date, d1: date, now: datetime, q: str = "") -> list[dict]:
    """/reports/all and its CSV: every break of d0..d1 plus the ones that were undone or deleted (from bt_audit)."""
    st = settings(cfg)
    tz = rules.cal.tz
    brs = _breaks(conn, rules, d0, d1, now)
    audit = audit_rows(conn, rules, d0, d1)
    fixes = fixes_by_break(audit)
    rows = []
    for b in brs:
        fl = break_flags(b, rules, st, fixes)
        rows.append({"date": b.shift_date, "name": b.name, "emp": b.emp or "", "no": b.no, "shift": b.shift,  # type: ignore[attr-defined]
                     "start": b.start.astimezone(tz), "end": b.end.astimezone(tz) if b.end else None,
                     "dur_s": b.dur_s, "over_s": b.over_s, "state": b.state.replace("_", " "),
                     "method": b.out_method + ("/" + b.in_method if b.in_method else ""),
                     "lead": ", ".join(x for x in dict.fromkeys([b.out_by, b.in_by]) if x),
                     "flags": [t for _, t in fl], "kinds": {k for k, _ in fl}, "removed": False})
    for a in audit:
        rb = a["removed"]
        if not rb:
            continue
        st_ts, en_ts = _ts(rb.get("start_ts")), _ts(rb.get("end_ts"))
        fl = [f"{ACTION_LABEL[a['action']]} by {a['actor']}" + (f": {a['reason']}" if a["reason"] and a["action"] != "undo" else "")]
        if is_test_name(a["name"], st):
            fl.append("test")
        rows.append({"date": a["day"], "name": a["name"], "emp": "", "no": None, "shift": rb.get("shift_name", ""),
                     "start": st_ts.astimezone(tz) if st_ts else None, "end": en_ts.astimezone(tz) if en_ts else None,
                     "dur_s": rb.get("duration_s"), "over_s": 0, "state": "removed",
                     "method": (rb.get("out_method") or "") + ("/" + rb["in_method"] if rb.get("in_method") else ""),
                     "lead": a["actor"], "flags": fl, "kinds": {"fix"} | ({"test"} if "test" in fl else set()), "removed": True})
    if q:
        qq = q.casefold()
        rows = [r for r in rows if qq in f"{r['name']} {r['emp']} {r['lead']} {r['method']} {' '.join(r['flags'])}".casefold()]
    epoch = datetime.min.replace(tzinfo=tz)
    rows.sort(key=lambda r: (r["date"], r["start"] or epoch), reverse=True)
    return rows


def collect(conn, rules: svc.Rules, cfg: dict, d: date, now: datetime) -> dict:
    st = settings(cfg)
    tz = rules.cal.tz
    lim = int(rules.limit.total_seconds())
    ws, we = workday_window(rules, d)
    ndays = max(1, int(st["repeat_days"]))
    allb = _breaks(conn, rules, d - timedelta(days=ndays - 1), d, now)
    br = [b for b in allb if b.shift_date == d]  # type: ignore[attr-defined]
    pilot = svc.pilot_report(conn, rules, d, now)
    q = lambda sql, *a: conn.execute(sql, a).fetchall()  # noqa: E731

    blocked = q("""SELECT e.ts, e.associate_id, e.shift_name, e.method, u.username AS by,
                          a.first_name || ' ' || a.last_name AS name
                   FROM bt_event e LEFT JOIN bt_associate a ON a.id = e.associate_id
                   LEFT JOIN bt_user u ON u.id = e.entered_by
                   WHERE e.shift_date = %s AND e.kind = 'blocked_extra_break' ORDER BY e.ts""", d)
    users = {u["id"]: u for u in q("SELECT id, username, full_name, role FROM bt_user")}
    undo = q("""SELECT actor_id, action, count(*) AS n FROM bt_audit
                WHERE shift_date = %s OR (shift_date IS NULL AND ts >= %s AND ts < %s) GROUP BY 1, 2""", d, ws, we)
    adds = q("""SELECT a.id, a.first_name || ' ' || a.last_name AS name, a.created_by, a.created_at, a.badge_printed_at,
                       a.active FROM bt_associate a
                WHERE a.created_via = 'kiosk' AND a.created_at >= %s AND a.created_at < %s ORDER BY a.created_at""", ws, we)
    not_printed = svc.not_printed_kiosk(conn)
    conn.commit()
    audit = audit_rows(conn, rules, d, d)
    fixes = fixes_by_break(audit)

    # ---- headline
    completed = [b for b in br if b.state == "completed"]
    within = [b for b in completed if b.dur_s <= lim and not b.extra]
    over_p = _over_people(br)
    head = {
        "people": len({b.aid for b in br}),
        "breaks": len(br),
        "completed": len(completed),
        "within_pct": round(100.0 * len(within) / len(completed), 1) if completed else None,
        "breaks_over": sum(1 for b in completed if b.dur_s > lim),
        "minutes_over": round(sum(b.over_s for b in br) / 60, 1),
        "people_over": len(over_p),
        "blocked": len(blocked),
        "no_return": sum(1 for b in br if b.state == "no_return"),
        "still_open": sum(1 for b in br if b.state == "open"),
        "first_over_warnings": len(pilot["second_break_warnings"]),
        "entries": pilot["entries"], "manual": pilot["manual"], "manual_pct": pilot["manual_pct"],
        "scan_pct": round(100.0 - pilot["manual_pct"], 1) if pilot["entries"] else 0.0,
        "windows": pilot["windows"],
        "scans_not_confirmed": pilot["scans_not_confirmed"],
        "test_like": sum(1 for b in br if is_test_name(b.name, st) or (b.dur_s is not None and b.dur_s < int(st["short_break_seconds"]))),
        "audit": len(audit),
    }
    test_breaks = [(b, [t for k, t in break_flags(b, rules, st, fixes) if k == "test"]) for b in br]
    test_breaks = [(b, t) for b, t in test_breaks if t]

    # ---- per person (today)
    people: dict = {}
    for b in br:
        p = people.setdefault(b.aid, {"name": b.name, "emp": b.emp, "shifts": [], "breaks": [], "over_s": 0, "total_s": 0,
                                      "flags": [], "methods": set(), "blocked": 0})
        if b.shift not in p["shifts"]:
            p["shifts"].append(b.shift)
        p["breaks"].append(b)
        p["over_s"] += b.over_s
        p["total_s"] += b.dur_s or 0
        p["methods"].add("scan" if b.out_method == "scan" else f"manual by {b.out_by or '?'}")
        if b.in_method:
            p["methods"].add("scan" if b.in_method == "scan" else f"manual by {b.in_by or '?'}")
    for e in blocked:
        if e["associate_id"] in people:
            people[e["associate_id"]]["blocked"] += 1
    for aid, p in people.items():
        bs = p["breaks"]
        n_over = sum(1 for b in bs if b.dur_s is not None and b.dur_s > lim)
        n_extra = sum(1 for b in bs if b.extra)
        f = []
        if n_over:
            f.append(("crit", f"{n_over} over {lim // 60}"))
        if n_extra:
            f.append(("crit", "3rd break" if n_extra == 1 else f"{n_extra} extra breaks"))
        if any(b.state == "no_return" for b in bs):
            f.append(("warn", "no return"))
        if any(b.state == "open" for b in bs):
            f.append(("off", "still out at report time"))
        first = bs[0]
        if len(bs) >= 2 and first.state == "completed" and first.dur_s > rules.first_break_alert.total_seconds():
            f.append(("warn", f"1st break over {int(rules.first_break_alert.total_seconds() // 60)}"))
        if p["blocked"]:
            f.append(("warn", f"{p['blocked']} blocked attempt" + ("s" if p["blocked"] > 1 else "")))
        if is_test_name(p["name"], st):
            f.insert(0, ("test", "test entry"))
        if any(k == "fix" for b in bs for k, _ in break_flags(b, rules, st, fixes)):
            f.append(("fix", "corrected"))
        p["flags"] = f
        p["break_flags"] = {b.id: break_flags(b, rules, st, fixes) for b in bs}
        p["over_limit"] = aid in over_p
        p["methods"] = sorted(p["methods"], key=lambda m: (m != "scan", m))
    plist = sorted(people.values(), key=lambda p: (-p["over_s"], not p["over_limit"], p["name"].casefold()))

    # ---- repeat offenders + 7-day trend
    days = [d - timedelta(days=i) for i in reversed(range(ndays))]
    trend, over_days = [], {}
    for dd in days:
        bd = [b for b in allb if b.shift_date == dd]  # type: ignore[attr-defined]
        comp = [b for b in bd if b.state == "completed"]
        wi = [b for b in comp if b.dur_s <= lim and not b.extra]
        op = _over_people(bd)
        trend.append({"date": dd.isoformat(), "breaks": len(bd),
                      "within_pct": round(100.0 * len(wi) / len(comp), 1) if comp else None, "people_over": len(op)})
        for aid, secs in op.items():
            nm = next(b.name for b in bd if b.aid == aid)
            o = over_days.setdefault(aid, {"name": nm, "days": [], "over_s": 0})
            o["days"].append(dd)
            o["over_s"] += secs
    repeat = sorted([o for o in over_days.values() if len(o["days"]) >= int(st["repeat_min_days"])],
                    key=lambda o: (-len(o["days"]), -o["over_s"], o["name"].casefold()))

    # ---- per lead
    leads: dict = {}

    def lead(username):
        return leads.setdefault(username, {"user": username, "out": 0, "in": 0, "undo": 0, "adds": 0, "blocked": 0,
                                           "corrections": 0, "flags": []})
    for b in br:
        if b.out_method == "manual":
            lead(b.out_by or "?")["out"] += 1
        if b.in_method == "manual":
            lead(b.in_by or "?")["in"] += 1
    for u in undo:
        who = users.get(u["actor_id"], {}).get("username", "?")
        if u["action"] in ("undo", "undo_add_associate"):
            lead(who)["undo"] += u["n"]
        else:
            lead(who)["corrections"] += u["n"]
    for a in adds:
        lead(users.get(a["created_by"], {}).get("username", "?"))["adds"] += 1
    for e in blocked:
        if e["by"]:
            lead(e["by"])["blocked"] += 1
    by_user = {u["username"]: u for u in users.values()}
    for L in leads.values():
        L["manual"] = L["out"] + L["in"]
        L["share"] = round(100.0 * L["manual"] / head["entries"], 1) if head["entries"] else 0.0
        u = by_user.get(L["user"])
        L["full_name"] = u["full_name"] if u else ""
        L["role"] = u["role"] if u else ""
        if L["manual"] >= int(st["manual_lead_threshold"]):
            L["flags"].append(f"{L['manual']} manual entries (threshold {st['manual_lead_threshold']})")
        if L["undo"] >= int(st["undo_lead_threshold"]):
            L["flags"].append(f"{L['undo']} undos")
        if u and u["full_name"]:
            own = [b for b in br if svc.norm_name(b.name) == svc.norm_name(u["full_name"])
                   and (b.out_by == L["user"] or b.in_by == L["user"])]
            if own:
                L["flags"].append(f"entered their own break ({len(own)}x)")
    for lname, who, n in pilot["anomalies"]["lead_many_for_one"]:
        if lname in leads:
            leads[lname]["flags"].append(f"{n} manual entries for {who}")
    llist = sorted(leads.values(), key=lambda L: (-L["manual"], -L["undo"], L["user"]))

    # ---- shifts
    shifts = []
    names = rules.cal.names() + sorted({b.shift for b in br} - set(rules.cal.names()))
    for sn in names:
        bs = [b for b in br if b.shift == sn]
        if not bs and sn not in rules.cal.names():
            continue
        comp = [b for b in bs if b.state == "completed"]
        ent = len(bs) + sum(1 for b in bs if b.in_method)
        man = sum(b.out_method == "manual" for b in bs) + sum(b.in_method == "manual" for b in bs)
        shifts.append({"name": sn, "people": len({b.aid for b in bs}), "breaks": len(bs),
                       "within_pct": round(100.0 * sum(1 for b in comp if b.dur_s <= lim and not b.extra) / len(comp), 1) if comp else None,
                       "breaks_over": sum(1 for b in comp if b.dur_s > lim),
                       "minutes_over": round(sum(b.over_s for b in bs) / 60, 1),
                       "people_over": len(_over_people(bs)),
                       "no_return": sum(1 for b in bs if b.state == "no_return"),
                       "blocked": sum(1 for e in blocked if e["shift_name"] == sn),
                       "manual_pct": round(100.0 * man / ent, 1) if ent else 0.0,
                       "avg_min": round(sum(b.dur_s for b in comp) / len(comp) / 60, 1) if comp else None})

    # ---- per hour (out-scans by start hour; peak people on break at once, minute resolution)
    hours = []
    minutes = [0] * 1440
    for b in br:
        if b.state == "no_return":
            continue                                    # unknown end: left out of "on break at once"
        end = b.end if b.state == "completed" else min(now, we)
        a = max(0, int((b.start - ws).total_seconds() // 60))
        z = min(1440, int(-(-(end - ws).total_seconds() // 60)))
        for m in range(a, z):
            minutes[m] += 1
    for h in range(24):
        h0 = ws + timedelta(hours=h)
        hours.append({"label": h0.astimezone(tz).strftime("%-I %p"),
                      "outs": sum(1 for b in br if h0 <= b.start < h0 + timedelta(hours=1)),
                      "peak": max(minutes[h * 60:(h + 1) * 60])})

    # ---- needs attention
    windows_cancel = pilot["windows"]["cancelled"] + pilot["windows"]["expired"]
    att = {
        "over": [p for p in plist if p["over_limit"]],
        "repeat": repeat,
        "no_return": [b for b in br if b.state == "no_return"],
        "blocked": blocked,
        "leads": [L for L in llist if L["flags"]],
        "pairs_two_leads": pilot["anomalies"]["pairs_two_leads"],
        "not_printed": not_printed,
        "added_today": adds,
        "anomalies": {"short_breaks": pilot["anomalies"]["short_breaks"], "open_stale": pilot["open_stale"],
                      "corrections": pilot["corrections"], "windows_unconfirmed": windows_cancel,
                      "scans_not_confirmed": pilot["scans_not_confirmed"], "skipped": pilot["window_rows"]["skipped"]},
    }
    return {"date": d, "generated": now, "window": (ws, we), "head": head, "people": plist, "leads": llist,
            "shifts": shifts, "hours": hours, "trend": trend, "attention": att, "pilot": pilot,
            "tests": {"breaks": test_breaks, "audit": audit},
            "rules": {"breaks": rules.breaks_per_shift, "minutes": lim // 60, "block": rules.block_extra,
                      "alert": int(rules.first_break_alert.total_seconds() // 60), "cap": int(rules.cap.total_seconds() // 60),
                      "reset": ws.astimezone(tz).strftime("%H:%M"), "tz": str(tz), "scope": rules.limit_scope,
                      "retention": int(cfg["retention"]["days"]), "keep": int(st["keep_days"]),
                      "shifts": [(s.name, s.start.strftime("%H:%M"), s.end.strftime("%H:%M")) for s in rules.cal.shifts]},
            "settings": st}


def summary(data: dict) -> dict:
    """Headline numbers for the /reports index (no names)."""
    h = data["head"]
    return {"date": data["date"].isoformat(), "generated": data["generated"].isoformat(), "people": h["people"],
            "breaks": h["breaks"], "within_pct": h["within_pct"], "people_over": h["people_over"],
            "minutes_over": h["minutes_over"], "blocked": h["blocked"], "no_return": h["no_return"],
            "manual_pct": h["manual_pct"]}


# ------------------------------------------------------------------ HTML
e = html.escape

CSS = """
:root{--bg:#f6f6f3;--surface:#fff;--ink:#1b1f1e;--muted:#5d6663;--line:#dcdfdb;--grid:#eceeea;--accent:#0f6b62;--bar:#2f7f75;
--bar2:#5b6fb0;--crit:#b3261e;--crit-bg:#fbe9e7;--warn:#8a5a00;--warn-bg:#fdf1d8;--ok:#2f6b2f;--ok-bg:#e6f2e3;--off:#6b6f74;--off-bg:#ececec;--info:#3b5ea8;--info-bg:#e8eefb;
--f-display:"Barlow Semi Condensed","Arial Narrow","Roboto Condensed",sans-serif;--f-body:"Source Sans 3","Segoe UI",system-ui,-apple-system,sans-serif;
--f-mono:"IBM Plex Mono",ui-monospace,Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#121615;--surface:#1a1f1e;--ink:#e6ebe9;--muted:#9aa5a1;--line:#2c3432;
--grid:#232a28;--accent:#4fc2b3;--bar:#4fb0a3;--bar2:#93a6e8;--crit:#ff8a80;--crit-bg:#3a1a18;--warn:#f2c063;--warn-bg:#332810;--ok:#8fd18a;
--ok-bg:#18301a;--off:#a3a8ad;--off-bg:#25292b;--info:#8fb0f0;--info-bg:#1b2540;color-scheme:dark}}
:root[data-theme="dark"]{--bg:#121615;--surface:#1a1f1e;--ink:#e6ebe9;--muted:#9aa5a1;--line:#2c3432;--grid:#232a28;--accent:#4fc2b3;--bar:#4fb0a3;
--bar2:#93a6e8;--crit:#ff8a80;--crit-bg:#3a1a18;--warn:#f2c063;--warn-bg:#332810;--ok:#8fd18a;--ok-bg:#18301a;--off:#a3a8ad;--off-bg:#25292b;--info:#8fb0f0;--info-bg:#1b2540;color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 var(--f-body);padding:28px max(16px,env(safe-area-inset-left,0px)) 56px}
.wrap{max-width:1120px;margin:0 auto;display:grid;gap:36px}
h1,h2,h3{font-family:var(--f-display);margin:0;line-height:1.15}
h1{font-size:clamp(30px,5vw,44px);font-weight:700}
h2{font-size:24px;font-weight:600;display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
h2 small{font:500 13px var(--f-mono);color:var(--muted)}
.eyebrow{font:500 12px var(--f-mono);letter-spacing:.08em;text-transform:uppercase;color:var(--accent)}
header{display:grid;gap:10px;border-bottom:2px solid var(--ink);padding-bottom:20px}
.shift{font:500 15px var(--f-mono);color:var(--muted);display:flex;gap:6px 18px;flex-wrap:wrap}
.shift b{color:var(--ink);font-weight:500}
.hr{font-size:13.5px;color:var(--warn);background:var(--warn-bg);padding:6px 10px;margin:0}
.tally{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:0;background:var(--surface);border-top:1px solid var(--line);border-left:1px solid var(--line);margin-top:8px}
.tally div{border-right:1px solid var(--line);border-bottom:1px solid var(--line);padding:12px 14px;display:grid;gap:2px;align-content:start}
.tally strong{font:600 30px var(--f-display);font-variant-numeric:tabular-nums}
.tally span{font-size:13.5px;color:var(--muted)}
.tally .c strong{color:var(--crit)}.tally .w strong{color:var(--warn)}.tally .g strong{color:var(--ok)}
section{display:grid;gap:14px}
.lead{color:var(--muted);margin:0;max-width:75ch}
ol.actions{list-style:none;margin:0;padding:0;display:grid;gap:10px}
.act{background:var(--surface);border:1px solid var(--line);border-left:5px solid var(--warn);padding:12px 16px;display:grid;gap:6px}
.act.crit{border-left-color:var(--crit)}.act.off{border-left-color:var(--off)}
.act-head{display:flex;gap:6px 12px;align-items:baseline;flex-wrap:wrap}
.act-head h3{font-size:19px;font-weight:600}
.act p{margin:0;max-width:80ch;font-size:15px}
.act ul{margin:0;padding-left:18px;font-size:15px;display:grid;gap:2px}
.act .fix{color:var(--muted)}.act .fix b{color:var(--accent)}
.allclear{background:var(--ok-bg);color:var(--ok);padding:14px 16px;font-weight:600}
.pill{font:500 11px var(--f-mono);letter-spacing:.06em;text-transform:uppercase;padding:2px 8px;border-radius:3px;white-space:nowrap}
.pill.crit{background:var(--crit-bg);color:var(--crit)}.pill.warn{background:var(--warn-bg);color:var(--warn)}
.pill.ok{background:var(--ok-bg);color:var(--ok)}.pill.off{background:var(--off-bg);color:var(--off)}
.st-tag{font:500 14px var(--f-mono);color:var(--muted)}
.mono{font-family:var(--f-mono);font-size:13px}
.scroll{overflow-x:auto;border:1px solid var(--line);background:var(--surface)}
table.matrix{border-collapse:collapse;width:100%;font-size:14px}
.matrix th,.matrix td{padding:7px 10px;border-bottom:1px solid var(--grid);text-align:left;vertical-align:top}
.matrix td.n,.matrix th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.matrix thead th{font:500 11.5px var(--f-mono);letter-spacing:.05em;text-transform:uppercase;color:var(--muted);white-space:nowrap}
.matrix thead th[data-k]{cursor:pointer;user-select:none}.matrix thead th[data-k]:hover{color:var(--ink)}
.matrix thead th.asc::after{content:" \\25B2"}.matrix thead th.desc::after{content:" \\25BC"}
.matrix tbody th{font:600 16px var(--f-display);white-space:nowrap}
.matrix tbody th small{display:block;font:400 11.5px var(--f-mono);color:var(--muted)}
.matrix tbody tr:hover>*{background:var(--grid)}
.cell{display:inline-flex;align-items:center;gap:5px;padding:1px 7px;border-radius:3px;font:500 12px var(--f-mono);margin:1px 2px 1px 0;white-space:nowrap}
.cell.ok{background:var(--ok-bg);color:var(--ok)}.cell.warn{background:var(--warn-bg);color:var(--warn)}
.cell.crit{background:var(--crit-bg);color:var(--crit)}.cell.off{background:var(--off-bg);color:var(--off)}
.cell.test{background:var(--info-bg);color:var(--info)}.cell.fix{background:var(--off-bg);color:var(--ink);outline:1px dashed var(--off)}
.bl .t{color:var(--info)}.bl em{font-style:normal;font:500 11px var(--f-mono);color:var(--info)}
.bl{list-style:none;margin:0;padding:0;font:400 13px var(--f-mono);display:grid;gap:1px;white-space:nowrap}
.bl .o{color:var(--crit);font-weight:500}.bl .x{color:var(--muted)}
.over{color:var(--crit);font-weight:600}
.tools{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.tools input{font:inherit;padding:7px 10px;border:1px solid var(--line);background:var(--surface);color:var(--ink);border-radius:4px;min-width:min(100%,280px)}
.chart{background:var(--surface);border:1px solid var(--line);padding:14px 14px 8px;overflow-x:auto}
.chart svg{display:block;width:100%;height:auto;min-width:560px}
.chart text{font-family:var(--f-mono);font-size:11px;fill:var(--muted)}
.chart .gl{stroke:var(--grid);stroke-width:1}.chart .base{stroke:var(--line);stroke-width:1}
.chart .col{fill:var(--bar)}.chart .col2{fill:var(--bar2)}.chart rect.col:hover,.chart rect.col2:hover{opacity:.75}
.chart .t{font-family:var(--f-display);font-size:15px;font-weight:600;fill:var(--ink)}
.charts{display:grid;gap:12px}
.spark{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr));gap:12px}
.spark .chart svg{min-width:0}
.spark .ln{fill:none;stroke:var(--bar);stroke-width:2}.spark .ln2{fill:none;stroke:var(--crit);stroke-width:2}
.spark .dot{fill:var(--bar);stroke:var(--surface);stroke-width:2}.spark .dot2{fill:var(--crit);stroke:var(--surface);stroke-width:2}
.spark .v{font-size:11px;fill:var(--ink)}
.appbar{display:flex;gap:8px 16px;flex-wrap:wrap;align-items:center;font:500 14px var(--f-mono)}
.appbar a{color:var(--accent)}.appbar a.btn{background:var(--accent);color:var(--surface);padding:6px 12px;border-radius:4px;text-decoration:none}
footer{font-size:13px;color:var(--muted);border-top:1px solid var(--line);padding-top:14px;display:grid;gap:4px}
footer b{color:var(--ink);font-weight:600}
@media (max-width:640px){body{padding-top:16px}.wrap{gap:28px}.tally strong{font-size:26px}.matrix th,.matrix td{padding:6px 7px}}
@media print{:root{--bg:#fff;--surface:#fff;--ink:#000;--muted:#444;--line:#bbb;--grid:#e5e5e5}
body{padding:0;font-size:12px}.wrap{max-width:none;gap:18px}.tools,.appbar{display:none}
.act,.chart,.scroll,section{break-inside:avoid}.scroll{overflow:visible}.chart svg{min-width:0}
.matrix tbody tr{break-inside:avoid}.matrix tr[hidden]{display:table-row}}
"""

JS = """
(function(){
var t=document.getElementById('people');if(!t)return;
var body=t.tBodies[0],rows=[].slice.call(body.rows),q=document.getElementById('q'),cnt=document.getElementById('qn');
function filter(){var s=(q.value||'').trim().toLowerCase(),n=0;rows.forEach(function(r){var on=!s||r.getAttribute('data-s').indexOf(s)>=0;r.hidden=!on;if(on)n++;});cnt.textContent=n+' of '+rows.length;}
q.addEventListener('input',filter);filter();
[].forEach.call(t.tHead.rows[0].cells,function(th,i){var k=th.getAttribute('data-k');if(!k)return;
th.setAttribute('tabindex','0');th.setAttribute('role','button');
function go(){var asc=!th.classList.contains('asc');[].forEach.call(t.tHead.rows[0].cells,function(h){h.classList.remove('asc','desc');});
th.classList.add(asc?'asc':'desc');
rows.sort(function(a,b){var x=a.cells[i].getAttribute('data-v'),y=b.cells[i].getAttribute('data-v');
var nx=parseFloat(x),ny=parseFloat(y),c=(!isNaN(nx)&&!isNaN(ny))?nx-ny:String(x).localeCompare(String(y));return asc?c:-c;});
rows.forEach(function(r){body.appendChild(r);});}
th.addEventListener('click',go);th.addEventListener('keydown',function(ev){if(ev.key==='Enter'||ev.key===' '){ev.preventDefault();go();}});});
})();
"""


def _fmt_hm(ts, tz) -> str:
    return ts.astimezone(tz).strftime("%-I:%M %p") if ts else ""


def _mmss(secs) -> str:
    secs = int(secs or 0)
    return f"{secs // 60}:{secs % 60:02d}"


def _pct(v) -> str:
    return "-" if v is None else f"{v:g}%"


def _bars_svg(title: str, values: list[int], labels: list[str], cls: str, unit: str, note: str) -> str:
    W, H, L, R, T, B = 960, 220, 34, 8, 30, 28
    n = len(values)
    top = max(1, max(values or [0]))
    step = 1 if top <= 6 else 2 if top <= 12 else 5 if top <= 30 else 10 if top <= 60 else 25
    ymax = -(-top // step) * step
    pw, ph = W - L - R, H - T - B
    slot = pw / n
    bw = max(2.0, slot - 4)
    y = lambda v: T + ph - ph * v / ymax  # noqa: E731
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{e(title)}">',
           f'<text class="t" x="{L}" y="18">{e(title)}</text>',
           f'<text x="{W - R}" y="18" text-anchor="end">{e(note)}</text>']
    v = 0
    while v <= ymax:
        out.append(f'<line class="{"base" if v == 0 else "gl"}" x1="{L}" x2="{W - R}" y1="{y(v):.1f}" y2="{y(v):.1f}"/>'
                   f'<text x="{L - 6}" y="{y(v) + 4:.1f}" text-anchor="end">{v}</text>')
        v += step
    for i, val in enumerate(values):
        x = L + i * slot + (slot - bw) / 2
        if val:
            h = ph * val / ymax
            r = min(4.0, bw / 2, h)
            yy = T + ph - h
            # rounded data end (top), square at the baseline
            out.append(f'<path class="{cls}" d="M{x:.1f},{T + ph:.1f} V{yy + r:.1f} Q{x:.1f},{yy:.1f} {x + r:.1f},{yy:.1f} '
                       f'H{x + bw - r:.1f} Q{x + bw:.1f},{yy:.1f} {x + bw:.1f},{yy + r:.1f} V{T + ph:.1f} Z">'
                       f'<title>{e(labels[i])}: {val} {e(unit)}</title></path>')
        if i % 2 == 0:
            out.append(f'<text x="{x + bw / 2:.1f}" y="{H - 8}" text-anchor="middle">{e(labels[i].replace(" ", "").lower())}</text>')
    out.append("</svg>")
    return "".join(out)


def _spark_svg(title: str, pts: list, cls: str, fmt, yr: tuple | None = None) -> str:
    W, H, L, R, T, B = 420, 126, 30, 30, 30, 22
    vals = [p for _, p in pts if p is not None]
    lo, hi = yr if yr else (0, max(1, max(vals or [1])))
    pw, ph = W - L - R, H - T - B
    n = len(pts)
    x = lambda i: L + (pw * i / (n - 1) if n > 1 else pw / 2)  # noqa: E731
    y = lambda v: T + ph - ph * (v - lo) / ((hi - lo) or 1)  # noqa: E731
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{e(title)}">', f'<text class="t" x="{L}" y="16">{e(title)}</text>',
           f'<line class="base" x1="{L}" x2="{W - R}" y1="{T + ph}" y2="{T + ph}"/>']
    seg, path = [], []
    for i, (lbl, v) in enumerate(pts):
        if v is None:
            if seg:
                path.append(seg); seg = []
            continue
        seg.append(f"{x(i):.1f},{y(v):.1f}")
    if seg:
        path.append(seg)
    for s in path:
        if len(s) > 1:
            out.append(f'<polyline class="{"ln" if cls == "dot" else "ln2"}" points="{" ".join(s)}"/>')
    for i, (lbl, v) in enumerate(pts):
        out.append(f'<text x="{x(i):.1f}" y="{H - 4}" text-anchor="middle">{e(lbl)}</text>')
        if v is None:
            out.append(f'<text x="{x(i):.1f}" y="{T + ph - 4}" text-anchor="middle">-</text>')
            continue
        out.append(f'<circle class="{cls}" cx="{x(i):.1f}" cy="{y(v):.1f}" r="4.5"><title>{e(lbl)}: {e(fmt(v))}</title></circle>')
        if i == n - 1 or v == max(vals) or v == min(vals):
            out.append(f'<text class="v" x="{x(i):.1f}" y="{y(v) - 8:.1f}" text-anchor="middle">{e(fmt(v))}</text>')
    out.append("</svg>")
    return "".join(out)


def _cell(kind: str, text: str) -> str:
    return f'<span class="cell {kind}">{e(text)}</span>'


def _act(sev: str, tag: str, title: str, when: str, body: str, fix: str = "") -> str:
    return (f'<li class="act {sev}"><div class="act-head"><span class="pill {sev}">{e(tag)}</span><h3>{e(title)}</h3>'
            f'<span class="st-tag">{e(when)}</span></div>{body}' + (f'<p class="fix"><b>Next:</b> {e(fix)}</p>' if fix else "") + "</li>")


def _ul(items: list[str], limit: int = 25) -> str:
    more = f"<li>... and {len(items) - limit} more (see Every associate)</li>" if len(items) > limit else ""
    return "<ul>" + "".join(f"<li>{i}</li>" for i in items[:limit]) + more + "</ul>"


def render(data: dict) -> str:
    ws, we = data["window"]
    tz = ws.tzinfo
    d = data["date"]
    h = data["head"]
    R = data["rules"]
    a = data["attention"]
    lim = R["minutes"]
    hm = lambda ts: _fmt_hm(ts, tz)  # noqa: E731
    dlabel = d.strftime("%A, %B %-d, %Y")

    # ---- tally
    tl = [("", h["people"], "people took breaks"), ("", h["breaks"], "breaks"),
          ("g" if (h["within_pct"] or 0) >= 90 else "w" if h["within_pct"] is not None else "", _pct(h["within_pct"]),
           f"of finished breaks within {lim} min"),
          ("c" if h["breaks_over"] else "g", h["breaks_over"], f"breaks over {lim} min"),
          ("c" if h["minutes_over"] else "g", f"{h['minutes_over']:g}", "minutes over, total"),
          ("c" if h["people_over"] else "g", h["people_over"], "people over the limit"),
          ("w" if h["blocked"] else "", h["blocked"], "3rd-break attempts blocked"),
          ("w" if h["no_return"] else "", h["no_return"], "no-return breaks"),
          ("w" if h["first_over_warnings"] else "", h["first_over_warnings"], f"2nd breaks after a 1st over {R['alert']} min"),
          ("", f"{h['scan_pct']:g}% / {h['manual_pct']:g}%", f"scan / manual ({h['entries']} entries)"),
          ("w" if h["windows"]["cancelled"] + h["windows"]["expired"] else "",
           f"{h['windows']['cancelled']} / {h['windows']['expired']}", "scan windows cancelled / expired"),
          ("", f"{h['test_like']} / {h['audit']}", "test-like breaks / undone or corrected")]
    tally = "".join(f'<div class="{c}"><strong>{e(str(n))}</strong><span>{e(t)}</span></div>' for c, n, t in tl)

    # ---- needs attention
    A = []
    if a["over"]:
        items = []
        for p in a["over"]:
            bs = ", ".join((f"#{b.no} {b.dur_s / 60:.1f}" if b.dur_s is not None else f"#{b.no} {b.state.replace('_', ' ')}")
                           + (" (3rd)" if b.extra else "") for b in p["breaks"])
            items.append(f'<b>{e(p["name"])}</b> <span class="over">+{p["over_s"] / 60:.1f} min</span> '
                         f'<span class="mono">({e(bs)} min)</span>')
        A.append(_act("crit", "Over limit", f"{len(a['over'])} " + ("person" if len(a["over"]) == 1 else "people")
                      + f" went over {lim} min", f"{h['minutes_over']:g} min over in total", _ul(items),
                      "the lead of each shift talks to the person; repeat cases go to HR."))
    if a["repeat"]:
        rd = data["settings"]["repeat_days"]
        items = [f'<b>{e(o["name"])}</b> over on {len(o["days"])} of the last {rd} workdays '
                 f'<span class="mono">({", ".join(x.strftime("%m-%d") for x in o["days"])}; +{o["over_s"] / 60:.1f} min)</span>'
                 for o in a["repeat"]]
        A.append(_act("crit", "Repeat", f"{len(a['repeat'])} repeat " + ("case" if len(a["repeat"]) == 1 else "cases"),
                      f"last {rd} workdays", _ul(items), "IT / HR decide the follow-up."))
    if a["no_return"]:
        items = [f'<b>{e(b.name)}</b> out at {hm(b.start)} ({e(b.shift)}), '
                 + ("scan" if b.out_method == "scan" else f"manual by {e(b.out_by or '?')}") + ", no return scan"
                 for b in a["no_return"]]
        A.append(_act("warn", "No return", f"{len(a['no_return'])} break" + ("" if len(a["no_return"]) == 1 else "s")
                      + " with no return scan", f"closed after {R['cap']} min", _ul(items),
                      "ask the lead what happened; an admin can close the break in Corrections with the real time."))
    if a["blocked"]:
        items = [f'<b>{e(x["name"] or "?")}</b> at {hm(x["ts"])} ('
                 + ("badge scan" if x["method"] == "scan" else f"manual by {e(x['by'] or '?')}") + ")" for x in a["blocked"]]
        A.append(_act("warn", "Blocked", f"{len(a['blocked'])} 3rd-break attempt" + ("" if len(a["blocked"]) == 1 else "s")
                      + " blocked", "nothing recorded", _ul(items), "the person already had 2 breaks; the lead follows up."))
    if a["leads"]:
        items = [f'<b>{e(L["user"])}</b>{" (" + e(L["full_name"]) + ")" if L["full_name"] else ""}: ' + e("; ".join(L["flags"]))
                 for L in a["leads"]]
        A.append(_act("warn", "Leads", "Unusual manual activity", f"{len(a['leads'])} lead" + ("" if len(a["leads"]) == 1 else "s"),
                      _ul(items), "check with the lead; badges should do most of the work once printed."))
    if a["pairs_two_leads"]:
        items = [f"<b>{e(n)}</b> {s}s, out by {e(o)}, in by {e(i)}" for n, s, o, i in a["pairs_two_leads"]]
        A.append(_act("warn", "Pilot", "Out and in by two different leads within 2 min", "possible mistake", _ul(items),
                      "an admin can delete the break in Corrections if it was a mistake."))
    if a["not_printed"]:
        today_ids = {x["id"] for x in a["added_today"]}
        items = [f'<b>{e(x["first_name"] + " " + x["last_name"])}</b> added {x["created_at"].astimezone(tz).strftime("%m-%d %-I:%M %p")}'
                 f' by {e(x["created_by_name"] or "?")}' + (" (this workday)" if x["id"] in today_ids else "") for x in a["not_printed"]]
        A.append(_act("off", "Badge", f"{len(a['not_printed'])} associate" + ("" if len(a["not_printed"]) == 1 else "s")
                      + " added at the kiosk without a printed badge", "now", _ul(items),
                      "print them in Admin > Badges (New, badge not printed)."))
    an = a["anomalies"]
    pil = []
    if an["short_breaks"]:
        pil.append("breaks under 1 min: " + ", ".join(f"{e(n)} {s}s" for n, s in an["short_breaks"]))
    if an["open_stale"]:
        pil.append(f"still open past {R['cap']} min at report time: " + ", ".join(e(n) for n in an["open_stale"]))
    if an["scans_not_confirmed"]:
        pil.append(f"{an['scans_not_confirmed']} badge scans never confirmed ({an['windows_unconfirmed']} windows cancelled or expired)")
    if an["skipped"]:
        pil.append(f"{an['skipped']} scan rows skipped at confirm (changed since the scan)")
    if an["corrections"]:
        pil.append(f"{an['corrections']} admin corrections")
    if pil:
        A.append(_act("off", "Pilot", "Pilot checks", "from the pilot report", _ul(pil), ""))
    attention = "".join(A) if A else '<li class="allclear">Clean workday. Nobody went over and nothing needs a follow-up.</li>'

    # ---- charts
    hours = data["hours"]
    labels = [x["label"] for x in hours]
    c1 = _bars_svg("Breaks started per hour", [x["outs"] for x in hours], labels, "col", "breaks started",
                   f"{h['breaks']} breaks")
    c2 = _bars_svg("Most people on break at the same time", [x["peak"] for x in hours], labels, "col2", "people at once (peak)",
                   "peak per hour; no-return breaks left out")
    tr = data["trend"]
    tl_lbl = [datetime.fromisoformat(x["date"]).strftime("%a %-d") for x in tr]
    s1 = _spark_svg(f"% within {lim} min, last {len(tr)} workdays", list(zip(tl_lbl, [x["within_pct"] for x in tr])), "dot",
                    lambda v: f"{v:g}%", (0, 100))
    s2 = _spark_svg(f"People over the limit, last {len(tr)} workdays", list(zip(tl_lbl, [x["people_over"] for x in tr])), "dot2",
                    lambda v: str(v))

    # ---- shifts
    srows = "".join(
        f'<tr><th>{e(s["name"].capitalize())}</th><td class="n">{s["people"]}</td><td class="n">{s["breaks"]}</td>'
        f'<td class="n">{_pct(s["within_pct"])}</td><td class="n">{"-" if s["avg_min"] is None else s["avg_min"]}</td>'
        f'<td class="n{" over" if s["breaks_over"] else ""}">{s["breaks_over"]}</td>'
        f'<td class="n{" over" if s["minutes_over"] else ""}">{s["minutes_over"]:g}</td><td class="n">{s["people_over"]}</td>'
        f'<td class="n">{s["no_return"]}</td><td class="n">{s["blocked"]}</td><td class="n">{s["manual_pct"]:g}%</td></tr>'
        for s in data["shifts"])
    shift_times = ", ".join(f"{n} {a_}-{b_}" for n, a_, b_ in R["shifts"])

    # ---- every associate
    prow = []
    for p in data["people"]:
        bl = []
        for b in p["breaks"]:
            tags = "".join(f" <em>[{e(t)}]</em>" for k, t in p["break_flags"][b.id] if k in ("test", "fix") and t != "test")
            if b.state == "completed":
                t = f"#{b.no} {hm(b.start)}-{hm(b.end)} {_mmss(b.dur_s)}"
                bl.append(f'<li class="{"o" if b.over_s else ""}">{e(t)}' + (f" (+{_mmss(b.over_s)})" if b.over_s else "") + tags + "</li>")
            elif b.state == "no_return":
                bl.append(f'<li class="x">#{b.no} {e(hm(b.start))} - no return{tags}</li>')
            else:
                bl.append(f'<li class="x">#{b.no} {e(hm(b.start))} - still out{tags}</li>')
        flags = "".join(f'<span class="cell {c}">{e(t)}</span>' for c, t in p["flags"]) or '<span class="cell ok">OK</span>'
        sev = 0 if p["over_limit"] else 1 if p["flags"] else 2
        search = f"{p['name']} {p['emp'] or ''} {' '.join(p['shifts'])} {' '.join(p['methods'])}".lower()
        prow.append(
            f'<tr data-s="{e(search)}"><th data-v="{e(p["name"].casefold())}">{e(p["name"])}<small>{e(p["emp"] or "no ID")}</small></th>'
            f'<td data-v="{e(", ".join(p["shifts"]))}">{e(", ".join(p["shifts"]))}</td>'
            f'<td data-v="{len(p["breaks"])}"><ul class="bl">{"".join(bl)}</ul></td>'
            f'<td class="n" data-v="{p["total_s"]}">{_mmss(p["total_s"])}</td>'
            f'<td class="n{" over" if p["over_s"] else ""}" data-v="{p["over_s"]}">{"+" + _mmss(p["over_s"]) if p["over_s"] else "-"}</td>'
            f'<td data-v="{sev}">{flags}</td><td data-v="{e(", ".join(p["methods"]))}" class="mono">{e(", ".join(p["methods"]))}</td></tr>')
    people_tbl = "".join(prow) or '<tr><td colspan="7">No breaks recorded this workday.</td></tr>'

    # ---- leads
    lrow = "".join(
        f'<tr><th>{e(L["user"])}<small>{e(L["full_name"] or L["role"] or "")}</small></th><td class="n">{L["out"]}</td>'
        f'<td class="n">{L["in"]}</td><td class="n">{L["manual"]} <span class="mono">({L["share"]:g}%)</span></td>'
        f'<td class="n">{L["undo"]}</td><td class="n">{L["adds"]}</td><td class="n">{L["blocked"]}</td><td class="n">{L["corrections"]}</td>'
        f'<td>' + ("".join(f'<span class="cell warn">{e(f)}</span>' for f in L["flags"]) or '<span class="cell ok">OK</span>') + "</td></tr>"
        for L in data["leads"])
    w = h["windows"]
    pil = data["pilot"]
    lrow += (f'<tr><th>Scan screen<small>badge scans, no PIN</small></th><td colspan="7" class="mono">'
             f'windows confirmed {w["confirmed"]} ({pil["window_rows"]["recorded"]} people recorded), cancelled {w["cancelled"]}, '
             f'expired {w["expired"]}; {pil["window_rows"]["removed"]} rows removed with x, {pil["window_rows"]["skipped"]} skipped'
             + (f'; scan to confirm avg {pil["avg_confirm_s"]:g} s' if pil["avg_confirm_s"] is not None else "") + "</td><td></td></tr>")

    # ---- test / correction activity (shown, never hidden: HR sees everything and can tell real from test)
    T = data["tests"]
    trow = "".join(
        f'<tr><th>{e(b.name)}<small>{e(b.emp or "no ID")}</small></th><td class="mono">#{b.no} {e(hm(b.start))}'
        f'{"-" + e(hm(b.end)) if b.end else ""}{" " + _mmss(b.dur_s) if b.dur_s is not None else " " + e(b.state.replace("_", " "))}</td>'
        f'<td>{"".join(_cell("test", t) for t in tags)}</td></tr>' for b, tags in T["breaks"])
    arow = "".join(
        f'<tr><th>{e(x["name"])}<small>{e(x["ts"].astimezone(tz).strftime("%m-%d %-I:%M %p"))}</small></th>'
        f'<td><span class="cell fix">{e(ACTION_LABEL.get(x["action"], x["action"]))}</span> by <b>{e(x["actor"])}</b></td>'
        f'<td>{e(x["detail"])}{(" &middot; reason: " + e(x["reason"])) if x["reason"] else ""}</td></tr>' for x in T["audit"])
    if trow or arow:
        tsec = ((f'<h3>Test-like entries ({len(T["breaks"])})</h3><div class="scroll"><table class="matrix"><thead><tr><th>Associate</th>'
                 f'<th>Break</th><th>Why tagged</th></tr></thead><tbody>{trow}</tbody></table></div>') if trow else "") + \
               ((f'<h3>Undone and corrected ({len(T["audit"])})</h3><div class="scroll"><table class="matrix"><thead><tr><th>Associate</th>'
                 f'<th>Action</th><th>What changed (from the audit trail)</th></tr></thead><tbody>{arow}</tbody></table></div>') if arow else "")
    else:
        tsec = '<p class="lead">No test-like entries, undos or corrections this workday.</p>'
    test_names = ", ".join(data["settings"]["test_names"])

    gen = data["generated"].astimezone(tz)
    title = f"Break Report {d.isoformat()}"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{e(title)}</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
{APP_BAR}
<header>
  <div class="eyebrow">Example Warehouse &middot; Break Tracker &middot; Daily workday report</div>
  <h1>Break Report</h1>
  <div class="shift"><span>Workday <b>{e(dlabel)}</b></span><span>{e(ws.strftime("%-m/%-d %-I:%M %p"))} to {e(we.strftime("%-m/%-d %-I:%M %p"))}</span><span>Generated {e(gen.strftime("%Y-%m-%d %-I:%M %p"))}</span></div>
  <p class="hr">Contains associate names and break times (HR data). Share only with supervisors, HR and management.</p>
  <div class="tally">{tally}</div>
</header>

<section>
  <h2>Needs attention <small>worst first</small></h2>
  <ol class="actions">{attention}</ol>
</section>

<section>
  <h2>Breaks per hour <small>when people go out, and peak coverage needed</small></h2>
  <div class="charts"><div class="chart">{c1}</div><div class="chart">{c2}</div></div>
</section>

<section>
  <h2>Per shift <small>{e(shift_times)}</small></h2>
  <div class="scroll"><table class="matrix"><thead><tr><th>Shift</th><th class="n">People</th><th class="n">Breaks</th>
  <th class="n">Within {lim}</th><th class="n">Avg min</th><th class="n">Over {lim}</th><th class="n">Min over</th>
  <th class="n">People over</th><th class="n">No return</th><th class="n">Blocked</th><th class="n">Manual</th></tr></thead>
  <tbody>{srows}</tbody></table></div>
  <p class="lead">Breaks count for the workday they started in. The 2-break limit is per workday, whatever the shift.</p>
</section>

<section>
  <h2>7-day trend <small>workdays {e(tr[0]["date"])} to {e(tr[-1]["date"])}</small></h2>
  <div class="spark"><div class="chart">{s1}</div><div class="chart">{s2}</div></div>
</section>

<section>
  <h2>Every associate <small>{len(data["people"])} people &middot; most minutes over first &middot; tap a column to sort</small></h2>
  <div class="tools"><input id="q" type="search" placeholder="Search name, ID, shift or lead" aria-label="Search associates"><span id="qn" class="mono"></span></div>
  <div class="scroll"><table class="matrix" id="people"><thead><tr><th data-k="name">Associate</th><th data-k="shift">Shift</th>
  <th data-k="breaks">Breaks (start-end, mm:ss)</th><th class="n" data-k="total">Total</th><th class="n" data-k="over">Over by</th>
  <th data-k="flags">Flags</th><th data-k="method">Method / lead</th></tr></thead>
  <tbody>{people_tbl}</tbody></table></div>
</section>

<section>
  <h2>Per lead <small>manual entries (out / in), undos, associates added, blocked attempts, admin corrections</small></h2>
  <div class="scroll"><table class="matrix"><thead><tr><th>Lead</th><th class="n">Out</th><th class="n">In</th><th class="n">Manual</th>
  <th class="n">Undos</th><th class="n">Added</th><th class="n">Blocked</th><th class="n">Corrections</th><th>Flags</th></tr></thead>
  <tbody>{lrow}</tbody></table></div>
</section>

<section>
  <h2>Test / correction activity <small>included in every number above; tagged so real and test can be told apart</small></h2>
  {tsec}
  <p class="lead">Tagged as test: names ending "(test)", {e(test_names)}, and breaks under {data["settings"]["short_break_seconds"]} s. Undone or deleted entries are no longer counted; their original values come from the audit trail.</p>
</section>

<footer>
  <span>Generated <b>{e(gen.strftime("%Y-%m-%d %-I:%M:%S %p %Z"))}</b> by the Break Tracker (CT 106) for workday {e(d.isoformat())}.</span>
  <span>Rules in force: <b>{R["breaks"]} breaks x {lim} min per workday</b>, each break on its own (no bank, no carry-over); a 3rd break is {"blocked" if R["block"] else "counted whole as over"}; the 2nd break warns when the 1st lasted over {R["alert"]} min; a break with no return scan closes after {R["cap"]} min. Workday resets at <b>{e(R["reset"])}</b> ({e(R["tz"])}); shifts {e(shift_times)}.</span>
  <span>Within {lim} = finished breaks of {lim}:00 or less (not a 3rd break). Over by = each break's time past {lim} min; a 3rd break counts whole. Manual % = lead entries out of all out + in entries. Times in Example Site ({e(R["tz"])}).</span>
  <span>Data kept {R["retention"]} days; reports kept {R["keep"]} days.</span>
</footer>
</div>
<script>{JS}</script>
</body>
</html>
"""


def render_index(summaries: list[dict], generated: datetime) -> str:
    rows = "".join(
        f'<tr><th><a href="{e(s["date"])}.html">{e(s["date"])}</a></th><td class="n">{s["breaks"]}</td>'
        f'<td class="n">{_pct(s["within_pct"])}</td><td class="n{" over" if s["people_over"] else ""}">{s["people_over"]}</td></tr>'
        for s in summaries) or '<tr><td colspan="4">No reports yet.</td></tr>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>Break Reports</title><style>{CSS}</style></head>
<body><div class="wrap"><header><div class="eyebrow">Example Warehouse &middot; Break Tracker</div><h1>Break Reports</h1>
<p class="hr">Contains associate names (HR data).</p></header>
<div class="scroll"><table class="matrix"><thead><tr><th>Workday</th><th class="n">Breaks</th><th class="n">Within 10</th>
<th class="n">People over</th></tr></thead><tbody>{rows}</tbody></table></div>
<footer><span>Updated {e(generated.isoformat(timespec="seconds"))}</span></footer></div></body></html>
"""


# ------------------------------------------------------------------ files
def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)


def list_summaries(out_dir: Path) -> list[dict]:
    out = []
    for p in sorted(Path(out_dir).glob("????-??-??.json"), reverse=True):
        if not DATE_RE.match(p.stem) or not p.with_suffix(".html").exists():
            continue
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            out.append({"date": p.stem, "breaks": "?", "within_pct": None, "people_over": "?"})
    return out


def purge(out_dir: Path, keep_days: int, today: date) -> int:
    cutoff = today - timedelta(days=keep_days)
    n = 0
    for p in Path(out_dir).glob("????-??-??.*"):
        try:
            d = date.fromisoformat(p.name[:10])
        except ValueError:
            continue
        if d < cutoff and p.suffix in (".html", ".json"):
            p.unlink(missing_ok=True)
            n += 1
    return n


def write_report(conn, rules: svc.Rules, cfg: dict, d: date, now: datetime, out_dir: str | Path | None = None,
                 do_purge: bool = True) -> Path:
    st = settings(cfg)
    out = Path(out_dir or st["dir"])
    out.mkdir(parents=True, exist_ok=True)
    data = collect(conn, rules, cfg, d, now)
    path = out / f"{d.isoformat()}.html"
    _atomic_write(path, render(data))
    _atomic_write(out / f"{d.isoformat()}.json", json.dumps(summary(data), indent=1))
    if do_purge:
        n = purge(out, int(st["keep_days"]), now.astimezone(rules.cal.tz).date())
        if n:
            log.info("report purge: removed %d files older than %d days", n, st["keep_days"])
    _atomic_write(out / "index.html", render_index(list_summaries(out), now.astimezone(rules.cal.tz)))
    h = data["head"]
    log.info("report %s written: %d breaks, %d people over, %d blocked, %d no-return -> %s",
             d, h["breaks"], h["people_over"], h["blocked"], h["no_return"], path)
    return path


# ------------------------------------------------------------------ serving (app)
def csp_for(page: str) -> str:
    """CSP for a stored report: only ITS inline <style>/<script> (sha256), nothing external, no network calls."""
    hs = lambda s: "'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'"  # noqa: E731
    styles = " ".join(hs(m) for m in re.findall(r"<style>(.*?)</style>", page, re.S)) or "'none'"
    scripts = " ".join(hs(m) for m in re.findall(r"<script>(.*?)</script>", page, re.S)) or "'none'"
    return (f"default-src 'none'; style-src {styles}; script-src {scripts}; img-src data:; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
