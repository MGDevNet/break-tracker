"""Database logic for the QR kiosk web app. The app is the ONLY writer of bt_scan/bt_break.

Pairing uses the same Pairer (toggle, 30 s debounce, 60 min cap) as the collector, but
state is loaded from the database per associate inside a transaction with an advisory
lock, so it is correct across threads/processes and restarts.
"""
from __future__ import annotations

import base64
import csv
import io
import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import psycopg
from psycopg.rows import dict_row
from werkzeug.security import check_password_hash, generate_password_hash

from ..models import Break, Scan
from ..pairing import Pairer
from ..shifts import ShiftCalendar

LOCK_NS = 53024                      # advisory lock namespace
TOKEN_RE = re.compile(r"^BT[A-Z2-7]{16}$")
PIN_RE = re.compile(r"^\d{6}$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_token() -> str:
    """'BT' + 16 base32 chars (80 bits). Uppercase+digits only: safe through any
    keyboard-wedge scanner layout and compact in QR alphanumeric mode."""
    return "BT" + base64.b32encode(secrets.token_bytes(10)).decode()


def normalize_code(raw: str) -> str | None:
    code = re.sub(r"\s+", "", raw or "").upper()
    return code if TOKEN_RE.match(code) else None


@dataclass
class Rules:
    cal: ShiftCalendar
    cap: timedelta
    debounce: timedelta
    limit: timedelta                       # one break's limit (10 min); each break stands alone
    reader: str
    breaks_per_shift: int = 2
    block_extra: bool = True
    first_break_alert: timedelta = timedelta(minutes=11)
    # What "per shift" means for the 2-break limit, break numbers and the 1st-break alert (IT 11-20):
    # "day" = per associate per workday (shift_date, ignoring the shift name; resets the next day). "shift" = per shift.
    limit_scope: str = "day"

    def period_name(self, shift_name: str):
        """shift_name filter for the limit period: None (= any shift of that day) when limit_scope is 'day'."""
        return shift_name if self.limit_scope == "shift" else None

    def same_period_sql(self, x: str, b: str) -> str:
        """SQL condition: rows x and b are in the same limit period."""
        cond = f"{x}.shift_date = {b}.shift_date"
        return cond + (f" AND {x}.shift_name = {b}.shift_name" if self.limit_scope == "shift" else "")

    @classmethod
    def from_config(cls, cfg: dict) -> "Rules":
        p = cfg["pairing"]
        r = cfg.get("rules", {})
        brk = r.get("break_minutes", p["limit_minutes"])
        return cls(ShiftCalendar.from_config(cfg["shifts"]), timedelta(minutes=p["cap_minutes"]),
                   timedelta(seconds=p["debounce_seconds"]), timedelta(minutes=brk),
                   cfg.get("web", {}).get("reader", "DRY Break Room kiosk"), int(r.get("breaks_per_shift", 2)),
                   bool(r.get("block_extra_breaks", True)), timedelta(minutes=r.get("first_break_alert_minutes", 11)),
                   "shift" if r.get("limit_scope", "day") == "shift" else "day")

    def payload(self) -> dict:
        return {"break_s": int(self.limit.total_seconds()), "breaks_per_shift": self.breaks_per_shift}

    def excess(self, break_no: int, seconds: int) -> int:
        """Seconds over the limit for ONE break: duration - 10 min, or the whole break if it is a 3rd+ break."""
        if break_no > self.breaks_per_shift:
            return max(0, int(seconds))
        return max(0, int(seconds) - int(self.limit.total_seconds()))


def connect(dsn: str) -> psycopg.Connection:
    return psycopg.connect(dsn, row_factory=dict_row, autocommit=True)   # writes use explicit transaction() blocks


# ------------------------------------------------------------------ scans / pairing
def lookup_badge(conn, code: str) -> dict | None:
    return conn.execute("SELECT id, first_name, last_name, active FROM bt_associate WHERE badge_token = %s",
                        (code,)).fetchone()


def _state(conn, aid: int, rules: Rules, now: datetime) -> tuple[dict | None, datetime | None]:
    ob = conn.execute("SELECT id, reader, start_ts, shift_name, shift_date FROM bt_break "
                      "WHERE associate_id = %s AND status = 'open' ORDER BY start_ts DESC LIMIT 1", (aid,)).fetchone()
    last = conn.execute("SELECT max(ts) AS t FROM bt_scan WHERE associate_id = %s", (aid,)).fetchone()["t"]
    return ob, last


def _period_count(conn, rules: Rules, aid: int, now: datetime) -> tuple[str, date, dict]:
    """Breaks this person already has in the limit period of `now` (n) and how many of them had no return (nr)."""
    sn, sd = rules.cal.assign(now)
    c = conn.execute("""SELECT count(*) AS n,
                               count(*) FILTER (WHERE status = 'no_return' OR (status = 'open' AND start_ts < %s)) AS nr
                        FROM bt_break WHERE associate_id = %s AND shift_date = %s
                          AND (%s::text IS NULL OR shift_name = %s)""",
                     (now - rules.cap, aid, sd, rules.period_name(sn), rules.period_name(sn))).fetchone()
    return sn, sd, c


def record(conn, rules: Rules, aid: int, now: datetime, method: str = "scan",
           entered_by: int | None = None, expect: str | None = None,
           debounce: timedelta | None = None, confirmed_at: datetime | None = None) -> dict:
    """Toggle one associate. Returns {"result": out|in|debounced|inactive|conflict|unknown, ...}.
    B16: a confirmed scan window records at the SCAN time (`now` = scan time) with debounce=0 (the window itself
    guards against doubles) and stores `confirmed_at` on the bt_scan row."""
    assert method in ("scan", "manual")
    deb = rules.debounce if debounce is None else debounce
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (LOCK_NS, aid))
        a = conn.execute("SELECT first_name, last_name, active FROM bt_associate WHERE id = %s", (aid,)).fetchone()
        if a is None:
            return {"result": "unknown"}
        name = f"{a['first_name']} {a['last_name']}"
        if not a["active"]:
            return {"result": "inactive", "name": name}
        ob, last = _state(conn, aid, rules, now)
        on_break = ob is not None and now - ob["start_ts"] <= rules.cap
        if expect == "out" and on_break or expect == "in" and not on_break:
            return {"result": "conflict", "name": name, "on_break": on_break}
        # IT 11-20: once a person has breaks_per_shift breaks this shift (completed, no-return or a stale open one),
        # an OUT is refused and NOTHING is recorded. Coming back IN is always allowed.
        bounce = last is not None and timedelta(0) <= now - last < deb
        if rules.block_extra and not on_break and not bounce:
            sn, sd, c = _period_count(conn, rules, aid, now)
            if c["n"] >= rules.breaks_per_shift:
                conn.execute("INSERT INTO bt_event (ts, associate_id, shift_name, shift_date, kind, method, entered_by) "
                             "VALUES (%s, %s, %s, %s, 'blocked_extra_break', %s, %s)", (now, aid, sn, sd, method, entered_by))
                return {"result": "blocked", "name": name, "breaks_taken": c["n"], "no_return": c["nr"],
                        "breaks_per_shift": rules.breaks_per_shift, "method": method}
        key = str(aid)
        p = Pairer(rules.cal.assign, rules.cap, deb)
        opens = [Break(associate=key, reader=ob["reader"], start_ts=ob["start_ts"], shift_name=ob["shift_name"],
                       shift_date=ob["shift_date"])] if ob else []
        p.restore(opens, {key: last} if last else {})
        changed = p.feed(Scan(now, key, rules.reader))
        if not changed:
            return {"result": "debounced", "name": name, "seconds": int((now - last).total_seconds())}
        if confirmed_at is None:
            conn.execute("INSERT INTO bt_scan (associate, ts, reader, associate_id, method, entered_by) "
                         "VALUES (%s, %s, %s, %s, %s, %s)", (name, now, rules.reader, aid, method, entered_by))
        else:
            conn.execute("INSERT INTO bt_scan (associate, ts, reader, associate_id, method, entered_by, confirmed_at) "
                         "VALUES (%s, %s, %s, %s, %s, %s, %s)", (name, now, rules.reader, aid, method, entered_by, confirmed_at))
        res: dict = {"name": name, "ts": now, "method": method, "prev_no_return": False}
        # receipt: exactly what this call changed, so a lead can undo it (B15)
        receipt = {"associate_id": aid, "scan_ts": now.isoformat(), "created_break": None, "updated": []}
        res["_receipt"] = receipt
        for b in changed:
            if ob and b.start_ts == ob["start_ts"]:
                receipt["updated"].append({"id": ob["id"], "status_after": b.status})
                conn.execute("UPDATE bt_break SET end_ts = %s, status = %s, duration_s = %s, in_method = %s WHERE id = %s",
                             (b.end_ts, b.status, b.duration_s, method if b.status == "completed" else None, ob["id"]))
                if b.status == "completed":
                    res.update(result="in", minutes=round(b.duration_s / 60, 1),
                               over=b.duration_s > rules.limit.total_seconds(), out_since=b.start_ts)
                else:
                    res["prev_no_return"] = True
            else:
                receipt["created_break"] = conn.execute(
                    "INSERT INTO bt_break (associate, reader, start_ts, status, shift_name, shift_date, "
                    "associate_id, out_method) VALUES (%s,%s,%s,'open',%s,%s,%s,%s) RETURNING id",
                    (name, b.reader, b.start_ts, b.shift_name, b.shift_date, aid, method)).fetchone()["id"]
                res["result"] = "out"
                res["_break_start"] = b.start_ts
                res["_shift"] = (b.shift_name, b.shift_date)
        if res.get("result") == "in":
            res["_break_start"] = ob["start_ts"]
            res["_shift"] = (ob["shift_name"], ob["shift_date"])
        if "_break_start" in res:
            res.update(break_info(conn, rules, aid, res.pop("_shift"), res.pop("_break_start"),
                                  duration_s=_dur(changed, ob) if res.get("result") == "in" else None))
        return res


def _dur(changed, ob):
    for b in changed:
        if ob and b.start_ts == ob["start_ts"] and b.duration_s is not None:
            return b.duration_s
    return None


def break_info(conn, rules: Rules, aid: int, shift: tuple, start: datetime, duration_s=None) -> dict:
    """Which break this is in the limit period (rules.limit_scope: the workday by default) and, after the return scan,
    how much it went over. Each break stands alone: nothing carries over from one break to the next."""
    pn = rules.period_name(shift[0])
    n = conn.execute("""SELECT count(*) AS n FROM bt_break
                        WHERE associate_id = %s AND shift_date = %s AND (%s::text IS NULL OR shift_name = %s)
                          AND start_ts < %s""", (aid, shift[1], pn, pn, start)).fetchone()["n"]
    no = n + 1
    out = {"break_no": no, "break_s": int(rules.limit.total_seconds()), "breaks_per_shift": rules.breaks_per_shift,
           "extra_break": no > rules.breaks_per_shift}
    if duration_s is not None:
        out.update(this_s=duration_s, over_s=rules.excess(no, duration_s))
        out["over_limit"] = out["over_s"] > 0 or out["extra_break"]
    elif no >= 2:
        # IT 11-20: warn at the start of the 2nd break if the 1st (of the period) lasted > first_break_alert (11 min)
        f = conn.execute("""SELECT status, duration_s FROM bt_break
                            WHERE associate_id = %s AND shift_date = %s AND (%s::text IS NULL OR shift_name = %s)
                            ORDER BY start_ts LIMIT 1""", (aid, shift[1], pn, pn)).fetchone()
        if f and f["status"] == "completed" and f["duration_s"] > rules.first_break_alert.total_seconds():
            out["first_break_alert"] = {"duration_s": f["duration_s"],
                                        "over_s": f["duration_s"] - int(rules.limit.total_seconds())}
    return out


def person_shift_stats(conn, rules: Rules, d: date, shift: str | None, now: datetime) -> list[dict]:
    """Per person per limit period (the workday by default, rules.limit_scope): each break's minutes, breaks over 10,
    minutes over (each break's excess; a 3rd+ break counts whole), flags. The running break counts too.
    With a shift filter, people with at least one break in that shift are listed (their numbers stay per day).
    Most minutes over first."""
    rows = conn.execute("""SELECT associate_id, associate, shift_name, start_ts, status, duration_s, out_method, in_method
                           FROM bt_break WHERE shift_date = %s ORDER BY start_ts""", (d,)).fetchall()
    lim = int(rules.limit.total_seconds())
    alert = rules.first_break_alert.total_seconds()
    day = rules.limit_scope == "day"
    blocked: dict = {}
    for r in conn.execute("""SELECT associate_id, shift_name, count(*) AS n FROM bt_event WHERE kind = 'blocked_extra_break'
                             AND shift_date = %s GROUP BY 1, 2""", (d,)).fetchall():
        k = (r["associate_id"], None if day else r["shift_name"])
        blocked[k] = blocked.get(k, 0) + r["n"]
    people: dict = {}
    for r in rows:
        who = r["associate_id"] or r["associate"]
        key = (who, None if day else r["shift_name"])
        p = people.setdefault(key, {"associate": r["associate"], "shift_name": r["shift_name"], "shifts": [], "breaks": 0,
                                    "break_list": [], "breaks_over": 0, "excess_s": 0, "longest_s": 0,
                                    "no_return": 0, "open_now": False, "manual": 0, "first_over_alert": False,
                                    "blocked": blocked.get((r["associate_id"], None if day else r["shift_name"]), 0)})
        p["associate"] = r["associate"]
        if r["shift_name"] not in p["shifts"]:
            p["shifts"].append(r["shift_name"])
        p["shift_name"] = ", ".join(p["shifts"])
        p["breaks"] += 1
        no = p["breaks"]
        p["manual"] += (r["out_method"] == "manual") + (r["in_method"] == "manual")
        secs = None
        if r["status"] == "completed":
            secs = r["duration_s"]
        elif r["status"] == "no_return":
            p["no_return"] += 1
            p["break_list"].append("no return")
        elif r["status"] == "open" and now - r["start_ts"] <= rules.cap:
            secs = int((now - r["start_ts"]).total_seconds()); p["open_now"] = True
        if secs is not None:
            p["break_list"].append(f"{secs / 60:.1f}" + (" (running)" if r["status"] == "open" else ""))
            p["longest_s"] = max(p["longest_s"], secs)
            p["breaks_over"] += secs > lim
            p["excess_s"] += rules.excess(no, secs)
            if no == 1 and r["status"] == "completed" and secs > alert:
                p["first_over_alert"] = True
    if shift:
        people = {k: v for k, v in people.items() if shift in v["shifts"]}
    out = []
    for p in people.values():
        p["extra_breaks"] = max(0, p["breaks"] - rules.breaks_per_shift)
        p["flags"] = [f for f, on in ((f"{p['breaks_over']} over {lim // 60}", p["breaks_over"] > 0),
                                      ("3rd break" if p["extra_breaks"] == 1 else f"{p['extra_breaks']} extra breaks", p["extra_breaks"] > 0),
                                      ("no return", p["no_return"] > 0),
                                      (f"1st break over {int(alert // 60)}", p["first_over_alert"]),
                                      (f"{p['blocked']} blocked break attempt" + ("s" if p["blocked"] != 1 else ""), p["blocked"] > 0))
                   if on]
        p["flagged"] = p["breaks_over"] > 0 or p["extra_breaks"] > 0
        p["minutes_over"] = round(p["excess_s"] / 60, 1)
        p["longest_min"] = round(p["longest_s"] / 60, 1)
        out.append(p)
    out.sort(key=lambda p: (-p["excess_s"], -p["extra_breaks"], -p["breaks_over"], p["associate"]))
    conn.commit()
    return out


def expire_open(conn, rules: Rules, now: datetime) -> list[str]:
    """Open breaks older than the cap -> no_return (Pairer.expire, in SQL). Returns readers."""
    with conn.transaction():
        rows = conn.execute("UPDATE bt_break SET status = 'no_return' WHERE status = 'open' AND start_ts < %s "
                            "RETURNING reader", (now - rules.cap,)).fetchall()
    return [r["reader"] for r in rows]


# ------------------------------------------------------------------ reads for pages
def current_shift(rules: Rules, now: datetime) -> tuple[str, date]:
    """Shift running now; between shifts, the one that started most recently."""
    name, d = rules.cal.assign(now)
    if name != "other":
        return name, d
    best = None
    for n in rules.cal.names():
        sd = rules.cal.latest_start(n, now)
        start = next(s for s in rules.cal.shifts if s.name == n).start
        key = (sd, start)
        if best is None or key > best[0]:
            best = (key, n, sd)
    return (best[1], best[2]) if best else ("other", d)


def current_shift_date(rules: Rules, now: datetime, shift: str | None = None) -> date:
    if shift:
        d = rules.cal.latest_start(shift, now)
        if d is not None:
            return d
    return current_shift(rules, now)[1]


def on_break_now(conn, rules: Rules, now: datetime) -> list[dict]:
    rows = conn.execute("SELECT b.associate_id, b.associate, b.start_ts, b.out_method FROM bt_break b "
                        "WHERE b.status = 'open' AND b.start_ts > %s ORDER BY b.start_ts", (now - rules.cap,)).fetchall()
    for r in rows:
        r["minutes"] = round((now - r["start_ts"]).total_seconds() / 60, 1)
        r["over"] = now - r["start_ts"] > rules.limit
    conn.commit()
    return rows


def shift_summary(conn, rules: Rules, d: date, shift: str | None = None) -> list[dict]:
    lim = int(rules.limit.total_seconds())
    rows = conn.execute(f"""
        SELECT shift_name, associate,
               count(*) FILTER (WHERE status = 'completed')                         AS breaks,
               round(avg(duration_s / 60.0)::numeric, 1)                            AS avg_min,
               round(max(duration_s / 60.0)::numeric, 1)                            AS max_min,
               count(*) FILTER (WHERE status = 'completed' AND duration_s > {lim})  AS over,
               count(*) FILTER (WHERE status = 'no_return')                         AS no_return,
               count(*) FILTER (WHERE status = 'open')                              AS open_now,
               count(*) FILTER (WHERE out_method = 'manual') + count(*) FILTER (WHERE in_method = 'manual') AS manual
        FROM bt_break WHERE shift_date = %s AND (%s::text IS NULL OR shift_name = %s)
        GROUP BY shift_name, associate
        ORDER BY shift_name, over DESC, avg_min DESC NULLS LAST, associate""", (d, shift, shift)).fetchall()
    conn.commit()
    return rows


def shift_breaks(conn, d: date, shift: str | None = None, rules: "Rules | None" = None) -> list[dict]:
    """One row per break with its number in the limit period (excess is computed by the caller with Rules.excess)."""
    rules = rules or Rules(ShiftCalendar([]), timedelta(minutes=60), timedelta(seconds=30), timedelta(minutes=10), "")
    rows = conn.execute("""
        SELECT b.shift_date, b.shift_name, b.associate,
               b.bn AS break_no, a.employee_id, b.start_ts, b.end_ts, b.duration_s, b.status,
               b.out_method, b.in_method
        FROM (SELECT x.*, row_number() OVER (PARTITION BY coalesce(x.associate_id::text, x.associate),
                                              CASE WHEN %s THEN x.shift_name END ORDER BY x.start_ts) AS bn
              FROM bt_break x WHERE x.shift_date = %s) b
        LEFT JOIN bt_associate a ON a.id = b.associate_id
        WHERE (%s::text IS NULL OR b.shift_name = %s)
        ORDER BY b.shift_name, b.start_ts, b.associate""", (rules.limit_scope == "shift", d, shift, shift)).fetchall()
    conn.commit()
    return rows


def manual_leaders(conn, now: datetime, days: int = 30, limit: int = 10) -> list[dict]:
    rows = conn.execute("""
        SELECT associate, count(*) AS manual, max(ts) AS last
        FROM bt_scan WHERE method = 'manual' AND ts > %s
        GROUP BY associate ORDER BY manual DESC, last DESC LIMIT %s""", (now - timedelta(days=days), limit)).fetchall()
    conn.commit()
    return rows


def search_active(conn, rules: Rules, q: str, now: datetime, limit: int = 8) -> list[dict]:
    words = [w for w in re.split(r"\s+", (q or "").strip()) if w][:4]
    if not words:
        return []
    where, args = [], []
    for w in words:
        like = w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(first_name ILIKE %s OR last_name ILIKE %s OR coalesce(employee_id,'') ILIKE %s)")
        args += [like, like, like]
    rows = conn.execute(f"""
        SELECT a.id, a.first_name, a.last_name, a.employee_id, ob.start_ts, ob.break_no
        FROM bt_associate a
        LEFT JOIN LATERAL (
            SELECT b.start_ts, (SELECT count(*) FROM bt_break x WHERE x.associate_id = a.id
                                AND {rules.same_period_sql("x", "b")} AND x.start_ts <= b.start_ts) AS break_no
            FROM bt_break b WHERE b.associate_id = a.id AND b.status = 'open' AND b.start_ts > %s
            ORDER BY b.start_ts DESC LIMIT 1) ob ON true
        WHERE a.active AND {' AND '.join(where)}
        ORDER BY a.last_name, a.first_name LIMIT %s""", [now - rules.cap, *args, limit]).fetchall()
    conn.commit()
    # (start/break_no were added 2026-11-20 for the lead session; old clients ignore them)
    return [{"id": r["id"], "name": f"{r['first_name']} {r['last_name']}", "employee_id": r["employee_id"],
             "on_break": r["start_ts"] is not None, "break_no": r["break_no"],
             "start": r["start_ts"].astimezone(timezone.utc).isoformat() if r["start_ts"] else None} for r in rows]


def lead_onbreak(conn, rules: "Rules", now: datetime) -> list[dict]:
    """'Currently on break' quick list for a lead session (ids included: leads only, never the public page)."""
    rows = conn.execute(f"""
        SELECT b.associate_id, b.associate, b.start_ts,
               (SELECT count(*) FROM bt_break x WHERE x.associate_id = b.associate_id
                  AND {rules.same_period_sql("x", "b")} AND x.start_ts <= b.start_ts) AS break_no
        FROM bt_break b JOIN bt_associate a ON a.id = b.associate_id AND a.active
        WHERE b.status = 'open' AND b.start_ts > %s AND b.start_ts <= %s
        ORDER BY b.start_ts""", (now - rules.cap, now)).fetchall()
    conn.commit()
    return [{"id": r["associate_id"], "name": r["associate"], "on_break": True, "break_no": r["break_no"],
             "start": r["start_ts"].astimezone(timezone.utc).isoformat()} for r in rows]


BATCH_MAX = 20


def batch_record(conn, rules: "Rules", uid: int, action: str, ids: list[int], now: datetime) -> list[dict]:
    """Send several people to break ('out') or back ('in'). Each person is recorded on their own (own transaction,
    same pairing/debounce/break-number rules, method='manual', entered_by=uid): one failure never blocks the rest.
    People in the other state are skipped and say so."""
    assert action in ("out", "in")
    out, seen = [], set()
    for aid in ids:
        if aid in seen:
            continue
        seen.add(aid)
        try:
            r = record(conn, rules, aid, now, "manual", entered_by=uid, expect=action)
        except Exception as e:  # noqa: BLE001 - keep going for the others
            r = {"result": "error", "error": type(e).__name__}
        if r.get("result") == "conflict":
            r["result"] = "skipped"
            r["reason"] = "already on break" if action == "out" else "not on break"
        elif r.get("result") == "debounced":
            r["reason"] = f"recorded {r.get('seconds', 0)} s ago"
        elif r.get("result") == "blocked":
            r["result"] = "skipped"
            r["blocked"] = True
            r["reason"] = f"no breaks left ({r['breaks_taken']} taken" + \
                (f", {r['no_return']} with no return scan" if r.get("no_return") else "") + ")"
        r["associate_id"] = aid
        r.pop("ts", None); r.pop("out_since", None)
        out.append(r)
    return out


# ------------------------------------------------------------------ B16: scan confirmation window (no PIN, IT 11-20)
# A badge scan adds the person to a window held by ONE browser tab (token). "Yes, send" records everyone at THEIR scan
# time; Cancel or the timeout records nothing. Everything lives in the DB, so it is safe across threads, restarts and
# two screens; recording uses the same per-associate lock as record().
WINDOW_MAX = BATCH_MAX


def plan_action(conn, rules: Rules, aid: int, now: datetime, method: str = "scan") -> dict:
    """What a scan at `now` would do, decided from the person's state. Writes nothing, except the bt_event row of a
    blocked 3rd break (as an instant scan does). {"action": "out"|"in", ...plan} or {"result": "blocked", ...}."""
    ob, _last = _state(conn, aid, rules, now)
    if ob is not None and now - ob["start_ts"] <= rules.cap:
        away = int((now - ob["start_ts"]).total_seconds())
        info = break_info(conn, rules, aid, (ob["shift_name"], ob["shift_date"]), ob["start_ts"], duration_s=away)
        return {"action": "in", "start": ob["start_ts"].astimezone(timezone.utc).isoformat(), "away_s": away,
                **{k: info[k] for k in ("break_no", "this_s", "over_s", "extra_break", "over_limit")}}
    sn, sd, c = _period_count(conn, rules, aid, now)
    if rules.block_extra and c["n"] >= rules.breaks_per_shift:
        conn.execute("INSERT INTO bt_event (ts, associate_id, shift_name, shift_date, kind, method, entered_by) "
                     "VALUES (%s, %s, %s, %s, 'blocked_extra_break', %s, NULL)", (now, aid, sn, sd, method))
        return {"result": "blocked", "breaks_taken": c["n"], "no_return": c["nr"], "breaks_per_shift": rules.breaks_per_shift}
    info = break_info(conn, rules, aid, (sn, sd), now)
    out = {"action": "out", "break_no": info["break_no"], "extra_break": info["extra_break"],
           "prev_no_return": ob is not None}
    if "first_break_alert" in info:
        out["first_break_alert"] = info["first_break_alert"]
    return out


def _deadline(conn, w: dict, secs: float) -> datetime:
    """A window closes `secs` after its OLDEST pending scan: no row is ever older than that when confirmed."""
    t = conn.execute("SELECT min(scan_ts) AS t FROM bt_scan_pending WHERE window_id = %s AND status = 'pending'",
                     (w["id"],)).fetchone()["t"]
    return (t or w["opened_at"]) + timedelta(seconds=secs)


def _close_window(conn, wid: int, outcome: str, now: datetime) -> None:
    row_status = {"expired": "expired", "cancelled": "cancelled"}[outcome]
    conn.execute("UPDATE bt_scan_pending SET status = %s, closed_at = %s WHERE window_id = %s AND status = 'pending'",
                 (row_status, now, wid))
    conn.execute("UPDATE bt_scan_window SET outcome = %s, closed_at = %s WHERE id = %s", (outcome, now, wid))


def _lock_window(conn, token: str | None):
    if not token or not isinstance(token, str) or len(token) > 64:
        return None
    return conn.execute("SELECT * FROM bt_scan_window WHERE token = %s FOR UPDATE", (token,)).fetchone()


def window_expire_due(conn, now: datetime, secs: float) -> int:
    """Open windows past their deadline -> expired (nothing recorded). Returns how many (for the metric)."""
    with conn.transaction():
        rows = conn.execute("""SELECT w.id FROM bt_scan_window w
                               WHERE w.outcome IS NULL AND coalesce((SELECT min(p.scan_ts) FROM bt_scan_pending p
                                   WHERE p.window_id = w.id AND p.status = 'pending'), w.opened_at) <= %s
                               FOR UPDATE SKIP LOCKED""", (now - timedelta(seconds=secs),)).fetchall()
        for r in rows:
            _close_window(conn, r["id"], "expired", now)
    return len(rows)


def window_state(conn, w: dict, now: datetime, secs: float) -> dict:
    """The open window as the scan page draws it. Names + plans only (no ids other than the row id for the ✕)."""
    rows = conn.execute("""SELECT p.id, p.action, p.scan_ts, p.plan, a.first_name, a.last_name
                           FROM bt_scan_pending p JOIN bt_associate a ON a.id = p.associate_id
                           WHERE p.window_id = %s AND p.status = 'pending' ORDER BY p.scan_ts, p.id""", (w["id"],)).fetchall()
    left = (_deadline(conn, w, secs) - now).total_seconds()
    out = [{"row": r["id"], "name": f"{r['first_name']} {r['last_name']}", "action": r["action"],
            "scan_ts": r["scan_ts"].astimezone(timezone.utc).isoformat(), **(r["plan"] or {})} for r in rows]
    return {"token": w["token"], "expires_in_s": max(0, int(left)), "window_s": int(secs), "rows": out,
            "out": sum(r["action"] == "out" for r in out), "in": sum(r["action"] == "in" for r in out)}


def window_add(conn, rules: Rules, token: str | None, aid: int, now: datetime, secs: float) -> dict:
    """A badge scan with confirmation on. {"result": added|duplicate|blocked|full, "name", "window": state|None,
    "previous": None|expired|cancelled|confirmed (the tab's old window was already closed)}."""
    import json
    a = conn.execute("SELECT first_name, last_name FROM bt_associate WHERE id = %s", (aid,)).fetchone()
    name = f"{a['first_name']} {a['last_name']}"
    with conn.transaction():
        w, prev, just = _lock_window(conn, token), None, False
        if w is not None and w["outcome"] is None and now >= _deadline(conn, w, secs):
            _close_window(conn, w["id"], "expired", now)
            w, prev, just = None, "expired", True
        elif w is not None and w["outcome"] is not None:
            w, prev = None, w["outcome"]
        if w is not None:
            if conn.execute("SELECT 1 FROM bt_scan_pending WHERE window_id = %s AND associate_id = %s AND status = 'pending'",
                            (w["id"], aid)).fetchone():
                return {"result": "duplicate", "name": name, "window": window_state(conn, w, now, secs)}
            n = conn.execute("SELECT count(*) AS n FROM bt_scan_pending WHERE window_id = %s AND status = 'pending'",
                             (w["id"],)).fetchone()["n"]
            if n >= WINDOW_MAX:
                return {"result": "full", "name": name, "max": WINDOW_MAX, "window": window_state(conn, w, now, secs)}
        plan = plan_action(conn, rules, aid, now)
        if plan.get("result") == "blocked":
            return {**plan, "name": name, "previous": prev, "just_expired": just,
                    "window": window_state(conn, w, now, secs) if w is not None else None}
        if w is None:
            w = conn.execute("INSERT INTO bt_scan_window (token, reader, opened_at, shift_date) VALUES (%s, %s, %s, %s) "
                             "RETURNING *", (secrets.token_urlsafe(18), rules.reader, now, rules.cal.assign(now)[1])).fetchone()
        action = plan.pop("action")
        rid = conn.execute("INSERT INTO bt_scan_pending (window_id, associate_id, scan_ts, action, plan) "
                           "VALUES (%s, %s, %s, %s, %s) RETURNING id", (w["id"], aid, now, action, json.dumps(plan))).fetchone()["id"]
        return {"result": "added", "name": name, "row": rid, "action": action, "previous": prev, "just_expired": just,
                "window": window_state(conn, w, now, secs)}


def window_get(conn, token: str, now: datetime, secs: float) -> dict:
    with conn.transaction():
        w = _lock_window(conn, token)
        if w is None:
            return {"result": "unknown_window"}
        if w["outcome"] is None and now >= _deadline(conn, w, secs):
            _close_window(conn, w["id"], "expired", now)
            return {"result": "expired", "just_expired": True}
        if w["outcome"] is not None:
            return {"result": w["outcome"]}
        return {"result": "open", "window": window_state(conn, w, now, secs)}


def window_remove(conn, token: str, row_id: int, now: datetime, secs: float) -> dict:
    """✕ on a row. When the last row goes, the window is closed as cancelled (nothing recorded)."""
    with conn.transaction():
        w = _lock_window(conn, token)
        if w is None:
            return {"result": "unknown_window"}
        if w["outcome"] is None and now >= _deadline(conn, w, secs):
            _close_window(conn, w["id"], "expired", now)
            return {"result": "expired", "just_expired": True}
        if w["outcome"] is not None:
            return {"result": w["outcome"]}
        n = conn.execute("UPDATE bt_scan_pending SET status = 'removed', closed_at = %s "
                         "WHERE id = %s AND window_id = %s AND status = 'pending'", (now, row_id, w["id"])).rowcount
        left = conn.execute("SELECT count(*) AS n FROM bt_scan_pending WHERE window_id = %s AND status = 'pending'",
                            (w["id"],)).fetchone()["n"]
        if left == 0:
            _close_window(conn, w["id"], "cancelled", now)
            return {"result": "emptied", "removed": n}
        return {"result": "removed" if n else "not_in_list", "removed": n, "window": window_state(conn, w, now, secs)}


def window_cancel(conn, token: str, now: datetime) -> dict:
    with conn.transaction():
        w = _lock_window(conn, token)
        if w is None:
            return {"result": "unknown_window"}
        if w["outcome"] is not None:
            return {"result": w["outcome"], "already": True}
        rows = conn.execute("SELECT count(*) AS n FROM bt_scan_pending WHERE window_id = %s AND status = 'pending'",
                            (w["id"],)).fetchone()["n"]
        _close_window(conn, w["id"], "cancelled", now)
        return {"result": "cancelled", "rows": rows}


def _confirm_row(conn, rules: Rules, p: dict, now: datetime) -> dict:
    """Re-validate one row at confirm time and record it at its scan time. Never raises."""
    aid, ts, action = p["associate_id"], p["scan_ts"], p["action"]
    newer = conn.execute("SELECT max(ts) AS t FROM bt_scan WHERE associate_id = %s AND ts >= %s", (aid, ts)).fetchone()["t"]
    if newer is not None:
        return {"result": "skipped", "reason": "changed since the scan", "newer_ts": newer.astimezone(timezone.utc).isoformat()}
    try:
        r = record(conn, rules, aid, ts, "scan", expect=action, debounce=timedelta(0), confirmed_at=now)
    except Exception as e:  # noqa: BLE001 - the others still go through
        return {"result": "error", "reason": "error: " + type(e).__name__}
    if r.get("result") == "conflict":
        return {"result": "skipped", "reason": "already on break" if action == "out" else "not on break any more"}
    if r.get("result") == "blocked":
        return {"result": "skipped", "blocked": True, "breaks_taken": r["breaks_taken"],
                "reason": f"no breaks left ({r['breaks_taken']} taken)"}
    if r.get("result") == "inactive":
        return {"result": "skipped", "reason": "badge deactivated"}
    if r.get("result") not in ("in", "out"):
        return {"result": "skipped", "reason": str(r.get("result"))}
    keep = ("result", "break_no", "break_s", "breaks_per_shift", "extra_break", "this_s", "over_s", "over_limit",
            "first_break_alert", "prev_no_return", "minutes", "over")
    return {k: r[k] for k in keep if k in r}


def window_confirm(conn, rules: Rules, token: str, now: datetime, secs: float) -> dict:
    """"Yes, send": every pending row is re-validated and recorded on its own (savepoint), at its SCAN time.
    Idempotent: a second confirm (double tap, retry) returns the stored results and records nothing."""
    import json
    with conn.transaction():
        w = _lock_window(conn, token)
        if w is None:
            return {"result": "unknown_window"}
        if w["outcome"] == "confirmed":
            return {**_confirmed_results(conn, w), "repeat": True}
        if w["outcome"] is not None:
            return {"result": w["outcome"]}
        if now >= _deadline(conn, w, secs):
            _close_window(conn, w["id"], "expired", now)
            return {"result": "expired", "just_expired": True}
        rows = conn.execute("SELECT * FROM bt_scan_pending WHERE window_id = %s AND status = 'pending' "
                            "ORDER BY scan_ts, id", (w["id"],)).fetchall()
        fresh = {}
        for p in rows:
            r = _confirm_row(conn, rules, p, now)
            fresh[p["id"]] = r
            conn.execute("UPDATE bt_scan_pending SET status = %s, reason = %s, closed_at = %s, result = %s WHERE id = %s",
                         ("recorded" if r["result"] in ("in", "out") else "skipped", r.get("reason"), now,
                          json.dumps(r, default=str), p["id"]))
        conn.execute("UPDATE bt_scan_window SET outcome = 'confirmed', closed_at = %s WHERE id = %s", (now, w["id"]))
        out = _confirmed_results(conn, w)
        for r in out["results"]:                # this call recorded them: the app counts metrics for these only
            r["_fresh"] = True
        return {**out, "repeat": False}


def _confirmed_results(conn, w: dict) -> dict:
    rows = conn.execute("""SELECT p.id, p.action, p.scan_ts, p.closed_at, p.status, p.result, p.plan,
                                  a.first_name, a.last_name
                           FROM bt_scan_pending p JOIN bt_associate a ON a.id = p.associate_id
                           WHERE p.window_id = %s AND p.status IN ('recorded', 'skipped') ORDER BY p.scan_ts, p.id""",
                        (w["id"],)).fetchall()
    res = [{"row": r["id"], "name": f"{r['first_name']} {r['last_name']}", "action": r["action"],
            "scan_ts": r["scan_ts"], "confirm_s": int((r["closed_at"] - r["scan_ts"]).total_seconds()),
            **(r["result"] or {"result": r["status"]})} for r in rows]
    n = sum(r["result"] in ("in", "out") for r in res)
    return {"result": "confirmed", "results": res, "recorded": n, "skipped": len(res) - n}


# ------------------------------------------------------------------ associates
def list_associates(conn, include_inactive: bool = False, q: str = "") -> list[dict]:
    sql = "SELECT * FROM bt_associate WHERE (%s OR active)"
    args: list = [include_inactive]
    if q:
        sql += " AND (first_name ILIKE %s OR last_name ILIKE %s OR coalesce(employee_id,'') ILIKE %s)"
        args += [f"%{q}%"] * 3
    rows = conn.execute(sql + " ORDER BY active DESC, last_name, first_name", args).fetchall()
    conn.commit()
    return rows


def _clean(s: str | None, maxlen: int = 60) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()[:maxlen]


def add_associate(conn, first: str, last: str, employee_id: str | None = None,
                  created_by: int | None = None, created_via: str = "admin") -> int:
    first, last, emp = _clean(first), _clean(last), _clean(employee_id, 30) or None
    if not first or not last:
        raise ValueError("first and last name are required")
    with conn.transaction():
        return conn.execute("INSERT INTO bt_associate (first_name, last_name, employee_id, badge_token, created_by, created_via) "
                            "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                            (first, last, emp, new_token(), created_by, created_via)).fetchone()["id"]


def update_associate(conn, aid: int, first: str, last: str, employee_id: str | None) -> None:
    first, last, emp = _clean(first), _clean(last), _clean(employee_id, 30) or None
    if not first or not last:
        raise ValueError("first and last name are required")
    with conn.transaction():
        conn.execute("UPDATE bt_associate SET first_name=%s, last_name=%s, employee_id=%s, updated_at=now() "
                     "WHERE id=%s", (first, last, emp, aid))


def set_active(conn, aid: int, active: bool) -> None:
    with conn.transaction():
        conn.execute("UPDATE bt_associate SET active=%s, updated_at=now(), "
                     "deactivated_at = CASE WHEN %s THEN NULL ELSE now() END WHERE id=%s", (active, active, aid))


def reissue_badge(conn, aid: int) -> str:
    """New token; the old QR stops working immediately."""
    tok = new_token()
    with conn.transaction():
        conn.execute("UPDATE bt_associate SET badge_token=%s, badge_printed_at=NULL, updated_at=now() WHERE id=%s",
                     (tok, aid))
    return tok


def import_csv(conn, data: bytes, max_rows: int = 2000) -> dict:
    text = data.decode("utf-8-sig", errors="replace")
    rd = csv.DictReader(io.StringIO(text))
    norm = {(h or "").strip().lower().replace(" ", "_"): h for h in (rd.fieldnames or [])}
    fk = norm.get("first_name") or norm.get("first") or norm.get("firstname")
    lk = norm.get("last_name") or norm.get("last") or norm.get("lastname")
    ek = norm.get("employee_id") or norm.get("employee") or norm.get("id")
    if not fk or not lk:
        raise ValueError("CSV needs a header row with first_name and last_name (employee_id optional)")
    out = {"added": 0, "skipped": 0, "errors": []}
    for i, row in enumerate(rd, start=2):
        if i - 1 > max_rows:
            out["errors"].append(f"stopped after {max_rows} rows"); break
        first, last = _clean(row.get(fk)), _clean(row.get(lk))
        emp = _clean(row.get(ek), 30) if ek else ""
        if not first and not last:
            continue
        if not first or not last:
            out["errors"].append(f"line {i}: missing first or last name"); continue
        if emp and conn.execute("SELECT 1 FROM bt_associate WHERE employee_id=%s", (emp,)).fetchone():
            out["skipped"] += 1; continue
        if not emp and conn.execute("SELECT 1 FROM bt_associate WHERE active AND lower(first_name)=lower(%s) "
                                    "AND lower(last_name)=lower(%s)", (first, last)).fetchone():
            out["skipped"] += 1; continue
        add_associate(conn, first, last, emp or None, created_via="import")
        out["added"] += 1
    conn.commit()
    return out


# ------------------------------------------------------------------ users, PINs, lockouts
def create_user(conn, username: str, password: str, role: str, full_name: str = "") -> int:
    username = _clean(username, 40).lower()
    if not re.match(r"^[a-z0-9._-]{3,40}$", username):
        raise ValueError("username: 3-40 chars, a-z 0-9 . _ -")
    if role not in ("admin", "supervisor"):
        raise ValueError("role must be admin or supervisor")
    check_password_policy(password)
    with conn.transaction():
        return conn.execute("INSERT INTO bt_user (username, full_name, role, pw_hash) VALUES (%s,%s,%s,%s) RETURNING id",
                            (username, _clean(full_name), role, generate_password_hash(password))).fetchone()["id"]


def check_password_policy(pw: str) -> None:
    if len(pw or "") < 12:
        raise ValueError("password must be at least 12 characters")


def set_password(conn, uid: int, password: str) -> None:
    """Also ends that user's current session (session_version bump)."""
    check_password_policy(password)
    with conn.transaction():
        conn.execute("UPDATE bt_user SET pw_hash=%s, session_version = session_version + 1 WHERE id=%s",
                     (generate_password_hash(password), uid))


def bump_session(conn, uid: int) -> int:
    """New login/logout: older sessions of this user become invalid. Returns the new version."""
    with conn.transaction():
        return conn.execute("UPDATE bt_user SET session_version = session_version + 1 WHERE id=%s "
                            "RETURNING session_version", (uid,)).fetchone()["session_version"]


def set_pin(conn, uid: int, pin: str | None) -> None:
    if pin is None:
        with conn.transaction():
            conn.execute("UPDATE bt_user SET pin_hash=NULL WHERE id=%s", (uid,))
        return
    if not PIN_RE.match(pin or ""):
        raise ValueError("PIN must be exactly 6 digits")
    for r in conn.execute("SELECT id, pin_hash FROM bt_user WHERE pin_hash IS NOT NULL AND id <> %s", (uid,)).fetchall():
        if check_password_hash(r["pin_hash"], pin):
            raise ValueError("that PIN is already used by another user; pick another")
    with conn.transaction():
        conn.execute("UPDATE bt_user SET pin_hash=%s WHERE id=%s", (generate_password_hash(pin), uid))


def verify_login(conn, username: str, password: str) -> dict | None:
    u = conn.execute("SELECT * FROM bt_user WHERE username=%s AND active", (_clean(username, 40).lower(),)).fetchone()
    ok = u is not None and check_password_hash(u["pw_hash"], password or "")
    if ok:
        conn.execute("UPDATE bt_user SET last_login=now() WHERE id=%s", (u["id"],))
    conn.commit()
    return u if ok else None


def verify_pin(conn, pin: str) -> dict | None:
    if not PIN_RE.match(pin or ""):
        return None
    for u in conn.execute("SELECT id, username, full_name, role, pin_hash FROM bt_user "
                          "WHERE active AND pin_hash IS NOT NULL").fetchall():
        if check_password_hash(u["pin_hash"], pin):
            conn.commit()
            return u
    conn.commit()
    return None


def list_users(conn) -> list[dict]:
    rows = conn.execute("SELECT id, username, full_name, role, active, pin_hash IS NOT NULL AS has_pin, "
                        "created_at, last_login FROM bt_user ORDER BY active DESC, username").fetchall()
    conn.commit()
    return rows


def set_user_active(conn, uid: int, active: bool) -> None:
    with conn.transaction():
        if not active:
            n = conn.execute("SELECT count(*) AS n FROM bt_user WHERE active AND role='admin' AND id<>%s", (uid,)).fetchone()["n"]
            me = conn.execute("SELECT role FROM bt_user WHERE id=%s", (uid,)).fetchone()
            if me and me["role"] == "admin" and n == 0:
                raise ValueError("cannot deactivate the last active admin")
        conn.execute("UPDATE bt_user SET active=%s WHERE id=%s", (active, uid))


def locked_until(conn, scope: str, now: datetime) -> datetime | None:
    r = conn.execute("SELECT locked_until FROM bt_lockout WHERE scope=%s", (scope,)).fetchone()
    conn.commit()
    return r["locked_until"] if r and r["locked_until"] and r["locked_until"] > now else None


def register_fail(conn, scope: str, now: datetime, max_fails: int = 5, lock: timedelta = timedelta(minutes=5)) -> datetime | None:
    with conn.transaction():
        r = conn.execute("""INSERT INTO bt_lockout (scope, fails) VALUES (%s, 1)
                            ON CONFLICT (scope) DO UPDATE SET fails = CASE
                              WHEN bt_lockout.locked_until IS NOT NULL AND bt_lockout.locked_until <= %s THEN 1
                              ELSE bt_lockout.fails + 1 END,
                              locked_until = CASE WHEN bt_lockout.locked_until <= %s THEN NULL ELSE bt_lockout.locked_until END
                            RETURNING fails""", (scope, now, now)).fetchone()
        if r["fails"] >= max_fails:
            conn.execute("UPDATE bt_lockout SET locked_until=%s, fails=0 WHERE scope=%s", (now + lock, scope))
            return now + lock
    return None


def clear_fails(conn, scope: str) -> None:
    with conn.transaction():
        conn.execute("DELETE FROM bt_lockout WHERE scope=%s", (scope,))


# ------------------------------------------------------------------ maintenance
def wipe_mock(conn) -> dict:
    """Delete all MOCK/test rows (names ending in '(test)'), before go-live."""
    with conn.transaction():
        s = conn.execute("DELETE FROM bt_scan WHERE associate LIKE '%%(test)'").rowcount
        b = conn.execute("DELETE FROM bt_break WHERE associate LIKE '%%(test)'").rowcount
        a = conn.execute("DELETE FROM bt_associate WHERE last_name LIKE '%%(test)'").rowcount
        conn.execute("DELETE FROM bt_meta WHERE key = 'cursor'")
    return {"scans": s, "breaks": b, "associates": a}


def purge_roster(conn, days: int, now: datetime) -> int:
    """Deactivated associates older than retention, with no remaining breaks, are deleted."""
    with conn.transaction():
        return conn.execute("""DELETE FROM bt_associate a WHERE NOT a.active AND a.deactivated_at < %s
                               AND NOT EXISTS (SELECT 1 FROM bt_break b WHERE b.associate_id = a.id)""",
                            (now - timedelta(days=days),)).rowcount


# ------------------------------------------------------------------ new associate from the scan page (lead + PIN)
NAME_EXTRA = set(" -'")
EMP_RE = re.compile(r"^[A-Za-z0-9-]{1,30}$")


def clean_person_name(raw: str, label: str) -> str:
    """Trim, collapse spaces, curly apostrophe -> '. 2-40 chars: letters (incl. accented), spaces, - and '."""
    s = re.sub(r"\s+", " ", (raw or "").replace("\u2019", "'").replace("\u2018", "'")).strip()
    if not 2 <= len(s) <= 40:
        raise ValueError(f"{label} must be 2-40 characters")
    if not all(ch.isalpha() or ch in NAME_EXTRA for ch in s) or not any(ch.isalpha() for ch in s):
        raise ValueError(f"{label}: letters, spaces, hyphens and apostrophes only")
    return s


def norm_name(s: str) -> str:
    """Case- and accent-insensitive key: 'José  O'Neil' == 'jose o'neil'."""
    import unicodedata
    s = unicodedata.normalize("NFKD", (s or "").replace("\u2019", "'")).casefold()
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"[\s-]+", " ", s).strip()


def find_name_duplicates(conn, rules: "Rules", first: str, last: str, now: datetime) -> list[dict]:
    key = (norm_name(first), norm_name(last))
    rows = conn.execute("SELECT id, first_name, last_name, employee_id FROM bt_associate WHERE active").fetchall()
    ids = [r["id"] for r in rows if (norm_name(r["first_name"]), norm_name(r["last_name"])) == key]
    if not ids:
        return []
    out = conn.execute("""SELECT a.id, a.first_name, a.last_name, a.employee_id,
                                 EXISTS (SELECT 1 FROM bt_break b WHERE b.associate_id = a.id AND b.status = 'open'
                                         AND b.start_ts > %s) AS on_break
                          FROM bt_associate a WHERE a.id = ANY(%s) ORDER BY a.id""", (now - rules.cap, ids)).fetchall()
    return [{"id": r["id"], "name": f"{r['first_name']} {r['last_name']}", "employee_id": r["employee_id"],
             "on_break": r["on_break"]} for r in out]


def local_day_start(now: datetime, tz) -> datetime:
    return now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)


def kiosk_create_associate(conn, rules: "Rules", uid: int, first: str, last: str, employee_id: str | None,
                           now: datetime, tz, force: bool = False, daily_max: int = 10) -> dict:
    """Returns {"result": created|possible_duplicate|employee_id_taken|cap_reached|invalid, ...}."""
    try:
        first = clean_person_name(first, "First name")
        last = clean_person_name(last, "Last name")
        emp = (employee_id or "").strip() or None
        if emp is not None and not EMP_RE.match(emp):
            raise ValueError("Employee ID: letters, digits and hyphens only (max 30)")
    except ValueError as e:
        return {"result": "invalid", "error": str(e)}
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (LOCK_NS + 1, uid))   # serialize per lead (cap)
        n = conn.execute("SELECT count(*) AS n FROM bt_associate WHERE created_via = 'kiosk' AND created_by = %s "
                         "AND created_at >= %s", (uid, local_day_start(now, tz))).fetchone()["n"]
        if n >= daily_max:
            return {"result": "cap_reached", "max": daily_max}
        if emp is not None:
            other = conn.execute("SELECT first_name, last_name, active FROM bt_associate WHERE lower(employee_id) = lower(%s)",
                                 (emp,)).fetchone()
            if other:
                return {"result": "employee_id_taken",
                        "name": f"{other['first_name']} {other['last_name']}" if other["active"] else None}
        dups = find_name_duplicates(conn, rules, first, last, now)
        if dups and not force:
            return {"result": "possible_duplicate", "matches": dups}
        aid = conn.execute("INSERT INTO bt_associate (first_name, last_name, employee_id, badge_token, created_by, "
                           "created_via, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,'kiosk',%s,%s) RETURNING id",
                           (first, last, emp, new_token(), uid, now, now)).fetchone()["id"]
    return {"result": "created", "associate": {"id": aid, "name": f"{first} {last}", "employee_id": emp,
                                                "on_break": False}, "forced": bool(dups)}


def kiosk_added_since(conn, since: datetime) -> list[dict]:
    rows = conn.execute("""SELECT a.id, a.first_name, a.last_name, a.employee_id, a.created_at, a.badge_printed_at,
                                  u.username AS created_by_name
                           FROM bt_associate a LEFT JOIN bt_user u ON u.id = a.created_by
                           WHERE a.created_via = 'kiosk' AND a.created_at >= %s ORDER BY a.created_at""", (since,)).fetchall()
    return rows


def not_printed_kiosk(conn) -> list[dict]:
    return conn.execute("""SELECT a.*, u.username AS created_by_name
                           FROM bt_associate a LEFT JOIN bt_user u ON u.id = a.created_by
                           WHERE a.active AND a.created_via = 'kiosk' AND a.badge_printed_at IS NULL
                           ORDER BY a.created_at""").fetchall()


def mark_printed(conn, ids: list[int], now: datetime) -> int:
    with conn.transaction():
        return conn.execute("UPDATE bt_associate SET badge_printed_at = %s WHERE id = ANY(%s) AND active",
                            (now, ids)).rowcount


# ------------------------------------------------------------------ public live view (scan page, no login)
def public_name(first: str, last: str, fmt: str = "first_last_initial") -> str:
    """'Maria', 'Gonzalez Ruiz' -> 'Maria G.' (default) or 'Maria Gonzalez Ruiz' (fmt='full')."""
    first, last = (first or "").strip(), (last or "").strip()
    if fmt == "full":
        return f"{first} {last}".strip()
    initial = next((ch for ch in last if ch.isalpha()), "")
    return f"{first} {initial.upper()}." if initial else first


def public_onbreak(conn, rules: "Rules", now: datetime, fmt: str = "full") -> list[dict]:
    """Open breaks (within the cap), longest first. ONLY a display name + start time: no IDs, no history."""
    rows = conn.execute(f"""
        SELECT b.start_ts, b.associate, a.first_name, a.last_name, p.n AS prior, f.first_s
        FROM bt_break b LEFT JOIN bt_associate a ON a.id = b.associate_id
        CROSS JOIN LATERAL (
            SELECT count(*) AS n
            FROM bt_break x
            WHERE {rules.same_period_sql("x", "b")} AND x.start_ts < b.start_ts
              AND (x.associate_id = b.associate_id OR (b.associate_id IS NULL AND x.associate = b.associate))) p
        LEFT JOIN LATERAL (
            SELECT y.duration_s AS first_s FROM bt_break y
            WHERE {rules.same_period_sql("y", "b")} AND y.start_ts < b.start_ts
              AND (y.associate_id = b.associate_id OR (b.associate_id IS NULL AND y.associate = b.associate))
            ORDER BY y.start_ts LIMIT 1) f ON true
        WHERE b.status = 'open' AND b.start_ts > %s AND b.start_ts <= %s
        ORDER BY b.start_ts, b.associate""", (now - rules.cap, now)).fetchall()
    out = []
    for r in rows:
        if r["first_name"] is not None:
            name = public_name(r["first_name"], r["last_name"], fmt)
        else:                                   # legacy rows without roster link: split the stored name
            parts = (r["associate"] or "").split(" ", 1)
            name = public_name(parts[0], parts[1] if len(parts) > 1 else "", fmt)
        out.append({"name": name, "start": r["start_ts"].astimezone(timezone.utc).isoformat(),
                    "break_no": r["prior"] + 1,
                    # IT 11-20: "1st break over" tag during the 2nd break (a flag only; no times)
                    "first_over": bool(r["first_s"] and r["first_s"] > rules.first_break_alert.total_seconds())})
    return out


# ------------------------------------------------------------------ corrections: undo (lead) + admin edits, all audited
def _jsonable(row) -> dict | None:
    if row is None:
        return None
    out = {}
    for k, v in dict(row).items():
        out[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


def _audit(conn, actor_id: int, action: str, aid: int, break_id, shift_date, reason, old, new, now: datetime) -> None:
    import json
    conn.execute("INSERT INTO bt_audit (ts, actor_id, action, associate_id, break_id, shift_date, reason, old, new) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (now, actor_id, action, aid, break_id, shift_date, reason,
                  json.dumps(old, default=str) if old is not None else None,
                  json.dumps(new, default=str) if new is not None else None))


def undo(conn, rules: Rules, receipt: dict, actor_id: int, now: datetime) -> dict:
    """Undo exactly one recorded out/in (a receipt from record()). Refuses if anything newer happened for that
    person, or if the rows were changed since. The removed rows are kept in bt_audit."""
    aid = receipt["associate_id"]
    scan_ts = datetime.fromisoformat(receipt["scan_ts"])
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (LOCK_NS, aid))
        newer = conn.execute("SELECT min(ts) AS t FROM bt_scan WHERE associate_id = %s AND ts > %s", (aid, scan_ts)).fetchone()["t"]
        if newer:
            return {"result": "refused", "reason": "newer scan", "newer_ts": newer}
        scan = conn.execute("SELECT * FROM bt_scan WHERE associate_id = %s AND ts = %s", (aid, scan_ts)).fetchone()
        if scan is None:
            return {"result": "refused", "reason": "already corrected"}
        created = None
        if receipt.get("created_break"):
            created = conn.execute("SELECT * FROM bt_break WHERE id = %s", (receipt["created_break"],)).fetchone()
            if created is None or created["status"] != "open" or created["start_ts"] != scan_ts:
                return {"result": "refused", "reason": "changed since"}
        updated = []
        for u in receipt.get("updated", []):
            row = conn.execute("SELECT * FROM bt_break WHERE id = %s", (u["id"],)).fetchone()
            if row is None or row["status"] != u["status_after"] or (u["status_after"] == "completed" and row["end_ts"] != scan_ts):
                return {"result": "refused", "reason": "changed since"}
            updated.append(row)
        conn.execute("DELETE FROM bt_scan WHERE associate_id = %s AND ts = %s", (aid, scan_ts))
        if created is not None:
            conn.execute("DELETE FROM bt_break WHERE id = %s", (created["id"],))
        for row in updated:                      # back to exactly how it was: an open break
            conn.execute("UPDATE bt_break SET end_ts = NULL, status = 'open', duration_s = NULL, in_method = NULL "
                         "WHERE id = %s", (row["id"],))
        sd = (created or (updated[0] if updated else None) or {}).get("shift_date") if (created or updated) else None
        _audit(conn, actor_id, "undo", aid, (created or (updated[0] if updated else {})).get("id") if (created or updated) else None,
               sd, "undo in lead session",
               {"scan": _jsonable(scan), "created_break": _jsonable(created), "updated_breaks": [_jsonable(r) for r in updated]},
               {"restored_open": [r["id"] for r in updated]}, now)
    return {"result": "undone", "undid": "out" if created is not None else "in"}


def undo_add_associate(conn, aid: int, actor_id: int, now: datetime) -> dict:
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (LOCK_NS, aid))
        if conn.execute("SELECT 1 FROM bt_scan WHERE associate_id = %s LIMIT 1", (aid,)).fetchone():
            return {"result": "refused", "reason": "has scans: undo those first"}
        a = conn.execute("SELECT * FROM bt_associate WHERE id = %s AND created_via = 'kiosk'", (aid,)).fetchone()
        if a is None:
            return {"result": "refused", "reason": "already corrected"}
        old = _jsonable(a)
        old.pop("badge_token", None)                    # never keep tokens in the audit
        conn.execute("DELETE FROM bt_associate WHERE id = %s", (aid,))
        _audit(conn, actor_id, "undo_add_associate", aid, None, None, "undo in lead session", old, None, now)
    return {"result": "undone", "undid": "add"}


class CorrectionError(ValueError):
    pass


def _reason(reason: str) -> str:
    r = re.sub(r"\s+", " ", reason or "").strip()
    if len(r) < 3:
        raise CorrectionError("a reason is required")
    return r[:300]


def _check_window(conn, rules: Rules, brk: dict, start: datetime, end: datetime | None) -> None:
    if end is not None and end <= start:
        raise CorrectionError("the end must be after the start")
    if end is not None and end - start > timedelta(hours=4):
        raise CorrectionError("a break cannot be longer than 4 hours")
    sn, sd = rules.cal.assign(start)
    if sd != brk["shift_date"]:
        raise CorrectionError(f"the start must stay within the workday {brk['shift_date']}")
    other_end = "coalesce(end_ts, start_ts + make_interval(secs => %s))"
    e = end or start + rules.cap
    clash = conn.execute(f"""SELECT start_ts FROM bt_break WHERE associate_id = %s AND id <> %s
                             AND start_ts < %s AND {other_end} > %s LIMIT 1""",
                         (brk["associate_id"], brk["id"], e, rules.cap.total_seconds(), start)).fetchone()
    if clash:
        raise CorrectionError("it would overlap another break of this person")


def _break_scans(conn, brk: dict) -> list:
    ts = [brk["start_ts"]] + ([brk["end_ts"]] if brk["end_ts"] else [])
    return conn.execute("SELECT * FROM bt_scan WHERE associate_id = %s AND ts = ANY(%s)", (brk["associate_id"], ts)).fetchall()


def admin_delete_break(conn, rules: Rules, break_id: int, admin_id: int, reason: str, now: datetime) -> None:
    reason = _reason(reason)
    with conn.transaction():
        brk = conn.execute("SELECT * FROM bt_break WHERE id = %s", (break_id,)).fetchone()
        if brk is None:
            raise CorrectionError("break not found")
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (LOCK_NS, brk["associate_id"]))
        scans = _break_scans(conn, brk)
        conn.execute("DELETE FROM bt_scan WHERE associate_id = %s AND ts = ANY(%s)",
                     (brk["associate_id"], [x["ts"] for x in scans]))
        conn.execute("DELETE FROM bt_break WHERE id = %s", (break_id,))
        _audit(conn, admin_id, "delete_break", brk["associate_id"], break_id, brk["shift_date"], reason,
               {"break": _jsonable(brk), "scans": [_jsonable(x) for x in scans]}, None, now)


def admin_edit_break(conn, rules: Rules, break_id: int, start: datetime, end: datetime | None, admin_id: int,
                     reason: str, now: datetime) -> None:
    reason = _reason(reason)
    with conn.transaction():
        brk = conn.execute("SELECT * FROM bt_break WHERE id = %s", (break_id,)).fetchone()
        if brk is None:
            raise CorrectionError("break not found")
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (LOCK_NS, brk["associate_id"]))
        if brk["status"] != "completed" and end is not None:
            raise CorrectionError("this break has no return yet: use 'close' to give it an end time")
        _check_window(conn, rules, brk, start, end if brk["status"] == "completed" else None)
        sn, _ = rules.cal.assign(start)
        dur = int((end - start).total_seconds()) if brk["status"] == "completed" else None
        conn.execute("UPDATE bt_scan SET ts = %s WHERE associate_id = %s AND ts = %s", (start, brk["associate_id"], brk["start_ts"]))
        if brk["status"] == "completed":
            conn.execute("UPDATE bt_scan SET ts = %s WHERE associate_id = %s AND ts = %s", (end, brk["associate_id"], brk["end_ts"]))
        conn.execute("UPDATE bt_break SET start_ts = %s, end_ts = %s, duration_s = %s, shift_name = %s WHERE id = %s",
                     (start, end if brk["status"] == "completed" else None, dur, sn, break_id))
        _audit(conn, admin_id, "edit_break", brk["associate_id"], break_id, brk["shift_date"], reason,
               {"start_ts": brk["start_ts"], "end_ts": brk["end_ts"], "duration_s": brk["duration_s"]},
               {"start_ts": start, "end_ts": end if brk["status"] == "completed" else None, "duration_s": dur}, now)


def admin_close_break(conn, rules: Rules, break_id: int, end: datetime, admin_id: int, reason: str, now: datetime) -> None:
    reason = _reason(reason)
    with conn.transaction():
        brk = conn.execute("SELECT * FROM bt_break WHERE id = %s", (break_id,)).fetchone()
        if brk is None or brk["status"] not in ("open", "no_return"):
            raise CorrectionError("only an open or no-return break can be closed")
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (LOCK_NS, brk["associate_id"]))
        if end > now:
            raise CorrectionError("the end cannot be in the future")
        _check_window(conn, rules, brk, brk["start_ts"], end)
        dur = int((end - brk["start_ts"]).total_seconds())
        conn.execute("INSERT INTO bt_scan (associate, ts, reader, associate_id, method, entered_by) VALUES (%s,%s,%s,%s,'manual',%s)",
                     (brk["associate"], end, brk["reader"], brk["associate_id"], admin_id))
        conn.execute("UPDATE bt_break SET end_ts = %s, status = 'completed', duration_s = %s, in_method = 'manual' WHERE id = %s",
                     (end, dur, break_id))
        _audit(conn, admin_id, "close_break", brk["associate_id"], break_id, brk["shift_date"], reason,
               {"status": brk["status"], "end_ts": None}, {"status": "completed", "end_ts": end, "duration_s": dur}, now)


def day_detail(conn, rules: Rules, aid: int, d: date) -> dict:
    """Admin corrections page: one person's breaks (with break no.), scans and audit rows for one workday."""
    breaks = conn.execute("""SELECT b.*, row_number() OVER (ORDER BY b.start_ts) AS break_no,
                                    (SELECT u.username FROM bt_scan s JOIN bt_user u ON u.id = s.entered_by
                                     WHERE s.associate_id = b.associate_id AND s.ts = b.start_ts) AS out_by,
                                    (SELECT u.username FROM bt_scan s JOIN bt_user u ON u.id = s.entered_by
                                     WHERE s.associate_id = b.associate_id AND s.ts = b.end_ts) AS in_by
                             FROM bt_break b WHERE b.associate_id = %s AND b.shift_date = %s ORDER BY b.start_ts""",
                          (aid, d)).fetchall()
    audit = conn.execute("""SELECT a.*, u.username AS actor FROM bt_audit a LEFT JOIN bt_user u ON u.id = a.actor_id
                            WHERE a.associate_id = %s AND (a.shift_date = %s OR a.shift_date IS NULL)
                            ORDER BY a.ts""", (aid, d)).fetchall()
    events = conn.execute("""SELECT e.*, u.username AS by FROM bt_event e LEFT JOIN bt_user u ON u.id = e.entered_by
                             WHERE e.associate_id = %s AND e.shift_date = %s ORDER BY e.ts""", (aid, d)).fetchall()
    conn.commit()
    return {"breaks": breaks, "audit": audit, "events": events}


# ------------------------------------------------------------------ pilot report (CLI + admin page)
def pilot_report(conn, rules: Rules, d: date, now: datetime) -> dict:
    """Everything it-tools/IT review per workday during the pilot. Names appear here (admin/CLI only)."""
    lim = int(rules.limit.total_seconds())
    alert = rules.first_break_alert.total_seconds()
    q = lambda sql, *a: conn.execute(sql, a).fetchall()  # noqa: E731
    br = q("""SELECT b.*, row_number() OVER (PARTITION BY coalesce(b.associate_id::text, b.associate) ORDER BY b.start_ts) AS bn
              FROM bt_break b WHERE b.shift_date = %s ORDER BY b.start_ts""", d)
    entries = sum(1 for b in br) + sum(1 for b in br if b["in_method"])
    manual = sum(b["out_method"] == "manual" for b in br) + sum(b["in_method"] == "manual" for b in br)
    scans_by = q("""SELECT u.username AS lead, s.associate, s.associate_id, s.ts FROM bt_scan s
                    JOIN bt_break b ON b.associate_id = s.associate_id AND (s.ts = b.start_ts OR s.ts = b.end_ts)
                    JOIN bt_user u ON u.id = s.entered_by
                    WHERE b.shift_date = %s AND s.method = 'manual'""", d)
    per_lead: dict = {}
    per_pair: dict = {}
    for r in scans_by:
        per_lead[r["lead"]] = per_lead.get(r["lead"], 0) + 1
        k = (r["lead"], r["associate"])
        per_pair[k] = per_pair.get(k, 0) + 1
    audit = q("""SELECT a.action, u.username AS actor FROM bt_audit a LEFT JOIN bt_user u ON u.id = a.actor_id
                 WHERE a.shift_date = %s OR (a.shift_date IS NULL AND (a.ts AT TIME ZONE %s)::date = %s)""",
              d, str(rules.cal.tz), d)
    undo_by: dict = {}
    for a in audit:
        if a["action"] in ("undo", "undo_add_associate"):
            undo_by[a["actor"]] = undo_by.get(a["actor"], 0) + 1
    firsts = {}
    for b in br:
        k = b["associate_id"] or b["associate"]
        if b["bn"] == 1:
            firsts[k] = b
    warn2 = [b["associate"] for b in br if b["bn"] == 2 and firsts.get(b["associate_id"] or b["associate"]) is not None
             and firsts[b["associate_id"] or b["associate"]]["status"] == "completed"
             and firsts[b["associate_id"] or b["associate"]]["duration_s"] > alert]
    pairs_by_two = q("""SELECT b.associate, b.duration_s, uo.username AS out_by, ui.username AS in_by FROM bt_break b
                        JOIN bt_scan so ON so.associate_id = b.associate_id AND so.ts = b.start_ts
                        JOIN bt_scan si ON si.associate_id = b.associate_id AND si.ts = b.end_ts
                        JOIN bt_user uo ON uo.id = so.entered_by JOIN bt_user ui ON ui.id = si.entered_by
                        WHERE b.shift_date = %s AND b.status = 'completed' AND b.duration_s < 120
                          AND so.entered_by <> si.entered_by""", d)
    kiosk_new = q("""SELECT first_name || ' ' || last_name AS name, badge_printed_at FROM bt_associate
                     WHERE created_via = 'kiosk' AND (created_at AT TIME ZONE %s)::date = %s ORDER BY created_at""",
                  str(rules.cal.tz), d)
    blocked = q("""SELECT a.first_name || ' ' || a.last_name AS name, count(*) AS n FROM bt_event e
                   JOIN bt_associate a ON a.id = e.associate_id WHERE e.shift_date = %s GROUP BY 1 ORDER BY 2 DESC""", d)
    # B16: scan confirmation windows (by the workday of their first scan)
    wins = {r["outcome"] or "open": r["n"] for r in q("""SELECT outcome, count(*) AS n FROM bt_scan_window
                                                          WHERE shift_date = %s GROUP BY 1""", d)}
    wrows = {r["status"]: r["n"] for r in q("""SELECT p.status, count(*) AS n FROM bt_scan_pending p
                                               JOIN bt_scan_window w ON w.id = p.window_id
                                               WHERE w.shift_date = %s GROUP BY 1""", d)}
    avg = q("""SELECT avg(extract(epoch FROM p.closed_at - p.scan_ts)) AS s, max(extract(epoch FROM p.closed_at - p.scan_ts)) AS mx
               FROM bt_scan_pending p JOIN bt_scan_window w ON w.id = p.window_id
               WHERE w.shift_date = %s AND p.status = 'recorded'""", d)[0]
    conn.commit()
    return {
        "date": d,
        "windows": {k: wins.get(k, 0) for k in ("confirmed", "cancelled", "expired", "open")},
        "window_rows": {k: wrows.get(k, 0) for k in ("recorded", "skipped", "removed", "cancelled", "expired", "pending")},
        "scans_not_confirmed": wrows.get("cancelled", 0) + wrows.get("expired", 0),
        "avg_confirm_s": round(float(avg["s"]), 1) if avg["s"] is not None else None,
        "max_confirm_s": round(float(avg["mx"]), 1) if avg["mx"] is not None else None,
        "breaks": len(br),
        "entries": entries, "manual": manual, "manual_pct": round(100.0 * manual / entries, 1) if entries else 0.0,
        "manual_by_lead": sorted(per_lead.items(), key=lambda x: -x[1]),
        "undo_by_lead": sorted(undo_by.items(), key=lambda x: -x[1]),
        "corrections": sum(a["action"] in ("delete_break", "edit_break", "close_break") for a in audit),
        "blocked": sum(b["n"] for b in blocked), "blocked_people": [(b["name"], b["n"]) for b in blocked],
        "second_break_warnings": warn2,
        "breaks_over": sum(1 for b in br if b["status"] == "completed" and b["duration_s"] > lim),
        "no_return": sum(1 for b in br if b["status"] == "no_return"),
        "open_stale": [b["associate"] for b in br if b["status"] == "open" and now - b["start_ts"] > rules.cap],
        "kiosk_added": [(k["name"], k["badge_printed_at"] is not None) for k in kiosk_new],
        "anomalies": {
            "short_breaks": [(b["associate"], b["duration_s"]) for b in br if b["status"] == "completed" and b["duration_s"] < 60],
            "pairs_two_leads": [(p["associate"], p["duration_s"], p["out_by"], p["in_by"]) for p in pairs_by_two],
            "lead_many_for_one": [(lead, who, n) for (lead, who), n in sorted(per_pair.items(), key=lambda x: -x[1]) if n >= 4],
        },
    }


def format_pilot_report(r: dict) -> str:
    L = [f"== {r['date']} ==",
         f"breaks: {r['breaks']}   entries: {r['entries']}   manual: {r['manual']} ({r['manual_pct']}%)",
         "manual entries per lead: " + (", ".join(f"{k} {v}" for k, v in r["manual_by_lead"]) or "none"),
         "undo per lead: " + (", ".join(f"{k} {v}" for k, v in r["undo_by_lead"]) or "none"),
         f"corrections (admin): {r['corrections']}",
         f"blocked 3rd-break attempts: {r['blocked']}" + (" (" + ", ".join(f"{n} x{c}" for n, c in r["blocked_people"]) + ")" if r["blocked_people"] else ""),
         f"2nd-break warnings (1st > alert): {len(r['second_break_warnings'])}" + (" (" + ", ".join(r["second_break_warnings"]) + ")" if r["second_break_warnings"] else ""),
         f"breaks over limit: {r['breaks_over']}   no return: {r['no_return']}   open > cap: {len(r['open_stale'])}",
         "scan windows: confirmed {confirmed}, cancelled {cancelled}, expired {expired}".format(**r["windows"]) +
         (f", open {r['windows']['open']}" if r["windows"]["open"] else "") +
         f"   scans not confirmed: {r['scans_not_confirmed']}" +
         f"   removed with x: {r['window_rows']['removed']}   skipped at confirm: {r['window_rows']['skipped']}" +
         ("   scan->confirm avg {} s (max {} s)".format(r["avg_confirm_s"], r["max_confirm_s"]) if r["avg_confirm_s"] is not None else ""),
         "added at kiosk: " + (", ".join(f"{n}{'' if p else ' (badge NOT printed)'}" for n, p in r["kiosk_added"]) or "none"),
         "anomalies:",
         "  breaks < 1 min: " + (", ".join(f"{n} {s}s" for n, s in r["anomalies"]["short_breaks"]) or "none"),
         "  out/in by different leads < 2 min: " + (", ".join(f"{n} {s}s ({o}->{i})" for n, s, o, i in r["anomalies"]["pairs_two_leads"]) or "none"),
         "  lead with >= 4 manual entries for one person: " + (", ".join(f"{l}: {w} x{n}" for l, w, n in r["anomalies"]["lead_many_for_one"]) or "none")]
    return "\n".join(L)
