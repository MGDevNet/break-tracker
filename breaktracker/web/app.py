"""Flask app: scan page (any Example Site browser), supervisor page, admin page, /metrics."""
from __future__ import annotations

import csv
import functools
import hmac
import io
import ipaddress
import logging
import threading
import os
import secrets
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, session, url_for)
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from prometheus_client import generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

from ..store import check_encoding
from . import service as svc
from .qr import qr_svg
from .webmetrics import WebMetrics

MANUAL_TOKEN_SECONDS = 120
DEFAULT_ALLOWED = ["10.0.0.0/16", "127.0.0.1/32"]   # Example Site internal ranges
PIN_GLOBAL_MAX = 20                                    # wrong PINs from ALL addresses in a lock window
PAGE_BUILD = "b18"     # scan pages from B16 on reload themselves when the server's build (or scan_confirm) changes


def create_app(cfg: dict, now_fn=svc.utcnow) -> Flask:
    w = cfg.setdefault("web", {})
    app = Flask(__name__)
    secret = os.environ.get(w.get("secret_key_env", "BT_SECRET_KEY"), "")
    if len(secret) < 32:
        raise RuntimeError("BT_SECRET_KEY (>=32 chars) must be set in /etc/break-tracker/env")
    if "kiosk_networks" in w and "allowed_networks" not in w:
        logging.getLogger("breaktracker").warning(
            "web.kiosk_networks is obsolete (no kiosk key since 2026-11-20); using web.allowed_networks default %s",
            DEFAULT_ALLOWED)
    app.config.update(SECRET_KEY=secret, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=bool(w.get("secure_cookies", False)), SESSION_COOKIE_NAME="bt_session",
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=float(w.get("max_session_hours", 12))), MAX_CONTENT_LENGTH=1024 * 1024)
    if w.get("behind_proxy"):
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    rules = svc.Rules.from_config(cfg)
    tz = ZoneInfo(cfg["shifts"].get("timezone", "America/New_York"))
    allowed_nets = [ipaddress.ip_network(n, strict=False) for n in w.get("allowed_networks", DEFAULT_ALLOWED)]
    idle = timedelta(minutes=float(w.get("idle_minutes", 30)))
    max_session = timedelta(hours=float(w.get("max_session_hours", 12)))
    refresh_keeps_alive = bool(w.get("refresh_keeps_alive", True))
    user_shifts = dict(w.get("user_shifts", {}))
    metrics_nets = [ipaddress.ip_network(n, strict=False) for n in w.get("metrics_allow", ["127.0.0.1/32"])]
    signer = URLSafeTimedSerializer(secret, salt="kiosk-manual")
    used_nonces: dict[str, tuple[datetime, set]] = {}     # nonce -> (first use, actions used: create/mark)
    create_max = int(w.get("kiosk_create_daily_max", 10))
    # Lead session (IT 11-20): one PIN -> up to 3 min of searches and batch actions; ends on Done, 60 s idle or the cap.
    session_max = timedelta(seconds=float(w.get("lead_session_seconds", 180)))
    session_idle = timedelta(seconds=float(w.get("lead_session_idle_seconds", 60)))
    # B16 (IT 11-20): a scan opens a confirmation window; "Yes, send" records at the scan times. No PIN.
    scan_confirm = bool(w.get("scan_confirm", True))
    window_s = float(w.get("confirm_window_seconds", 120))
    lead_sessions: dict[str, dict] = {}
    sess_lock = threading.Lock()
    session_signer = URLSafeTimedSerializer(secret, salt="lead-session")
    log = logging.getLogger("breaktracker")
    dsn = cfg["store"]["dsn"]
    with svc.connect(dsn) as c0:          # refuse to start on a SQL_ASCII/non-UTF8 database
        check_encoding(c0)

    def conn():
        if "db" not in g:
            g.db = svc.connect(dsn)
        return g.db

    @app.teardown_appcontext
    def _close(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def gauges():
        now = now_fn()
        with svc.connect(dsn) as c:
            rows = svc.on_break_now(c, rules, now)
            sn, d = svc.current_shift(rules, now)
            m = c.execute("SELECT count(*) FILTER (WHERE out_method='manual') + count(*) FILTER (WHERE in_method='manual') AS n "
                          "FROM bt_break WHERE shift_date=%s AND shift_name=%s", (d, sn)).fetchone()["n"]
            stats = svc.person_shift_stats(c, rules, d, sn, now)
        alert = timedelta(minutes=cfg["pairing"]["alert_minutes"])
        return {"reader": rules.reader, "on": len(rows), "over": sum(r["over"] for r in rows),
                "alert": sum(now - r["start_ts"] > alert for r in rows), "manual_shift": m,
                "people_flagged": sum(p["flagged"] for p in stats), "extra_breaks": sum(p["extra_breaks"] for p in stats),
                "breaks_over": sum(p["breaks_over"] for p in stats)}

    metrics = WebMetrics(gauges)
    metrics.retention_days.set(cfg["retention"]["days"])
    app.extensions["bt_metrics"] = metrics
    app.extensions["bt_rules"] = rules
    app.extensions["bt_window_s"] = window_s

    # ---------------------------------------------------------------- helpers
    def ip_in(nets) -> bool:
        try:
            ip = ipaddress.ip_address(request.remote_addr or "")
        except ValueError:
            return False
        return any(ip in n for n in nets)

    def require_scan_client():
        # Allowed network is enforced for every route in _network(). The custom header makes a
        # cross-site page unable to post scans without a CORS preflight (which we never answer).
        if request.headers.get("X-BT") != "1":
            abort(403)

    @app.before_request
    def _network():
        if request.path == "/metrics":
            return None                      # own allow-list (Prometheus)
        if not ip_in(allowed_nets):
            abort(403)

    def local(ts):
        return ts.astimezone(tz) if ts else None

    app.jinja_env.filters["hm"] = lambda ts: local(ts).strftime("%-I:%M %p") if ts else ""
    app.jinja_env.filters["dt"] = lambda ts: local(ts).strftime("%Y-%m-%d %-I:%M %p") if ts else ""
    app.jinja_env.filters["dtl"] = lambda ts: local(ts).strftime("%Y-%m-%dT%H:%M:%S") if ts else ""   # seconds kept: an untouched field must not round

    def csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        return session["csrf"]

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.before_request
    def _csrf():
        if request.method == "POST" and not request.path.startswith("/api/scan") \
                and not request.path.startswith("/api/kiosk/"):   # scan APIs: allow-list + X-BT header
            sent = request.form.get("csrf") or request.headers.get("X-CSRF", "")
            if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
                abort(400, "CSRF check failed; reload the page")

    @app.after_request
    def _headers(resp):
        resp.headers["Content-Security-Policy"] = g.get("csp") or ("default-src 'self'; img-src 'self' data:; style-src 'self'; "
                                                   "script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Frame-Options"] = "DENY"
        if not request.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    BACKGROUND = {"api_onbreak"}         # auto-refresh endpoints

    def current_user():
        """Valid only if: same session_version as bt_user (one session per user), idle < idle_minutes,
        and login < max_session_hours ago. Auto-refresh counts as activity only if refresh_keeps_alive."""
        if "user" in g:
            return g.user
        g.user = None
        uid = session.get("uid")
        if not uid:
            return None
        now = now_fn().timestamp()
        login_at, last = float(session.get("login_at", 0)), float(session.get("last_active", 0))
        if now - login_at > max_session.total_seconds() or now - last > idle.total_seconds():
            session.clear()
            g.session_expired = True
            return None
        u = conn().execute("SELECT id, username, full_name, role, session_version FROM bt_user WHERE id=%s AND active",
                           (uid,)).fetchone()
        if u is None or u["session_version"] != session.get("sv"):
            session.clear()
            g.session_expired = True
            return None
        if request.endpoint not in BACKGROUND or refresh_keeps_alive:
            session["last_active"] = now
        g.user = u
        return u

    app.jinja_env.globals["current_user"] = current_user

    def login_required(role: str | None = None):
        def deco(f):
            @functools.wraps(f)
            def inner(*a, **kw):
                u = current_user()
                if u is None:
                    if request.path.startswith("/api/"):
                        abort(401)
                    if g.get("session_expired"):
                        flash("Your session ended (idle 30 min, 12 h limit, or a newer login). Please log in again.")
                    return redirect(url_for("login", next=request.path))
                if role == "admin" and u["role"] != "admin":
                    abort(403)
                return f(*a, **kw)
            return inner
        return deco

    def scan_payload(res: dict) -> dict:
        out = {k: v for k, v in res.items() if k not in ("ts", "out_since") and not k.startswith("_")}
        if res.get("ts"):
            out["time"] = local(res["ts"]).strftime("%-I:%M %p")
        if res.get("out_since"):
            out["out_since"] = local(res["out_since"]).strftime("%-I:%M %p")
        return out

    def account(res: dict, method: str):
        if res.get("result") == "in":
            metrics.breaks.labels(rules.reader).inc()
            metrics.duration.labels(rules.reader).observe(res["minutes"] * 60)
            if res["over"]:
                metrics.breaks_over.labels(rules.reader).inc()
        if res.get("prev_no_return"):
            metrics.no_return.labels(rules.reader).inc()
        if res.get("result") in ("in", "out"):
            metrics.scans.labels("kiosk").inc()
            if method == "manual":
                metrics.manual.labels(rules.reader, res["result"]).inc()

    # ---------------------------------------------------------------- public
    @app.get("/healthz")
    def healthz():
        conn().execute("SELECT 1").fetchone(); conn().commit()
        return "ok\n"

    @app.get("/metrics")
    def prom():
        if not ip_in(metrics_nets):
            abort(403)
        return Response(generate_latest(metrics.registry), mimetype=CONTENT_TYPE_LATEST)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        now = now_fn()
        scope = f"login:{request.remote_addr}"
        if request.method == "POST":
            if svc.locked_until(conn(), scope, now):
                flash("Too many failed logins. Try again in 5 minutes.")
                return render_template("login.html"), 429
            u = svc.verify_login(conn(), request.form.get("username", ""), request.form.get("password", ""))
            if u:
                svc.clear_fails(conn(), scope)
                session.clear()
                session.permanent = True
                session["uid"] = u["id"]
                session["sv"] = svc.bump_session(conn(), u["id"])   # older sessions of this user die
                session["login_at"] = session["last_active"] = now.timestamp()
                nxt = request.args.get("next", "")
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("sup"))
            svc.register_fail(conn(), scope, now)
            flash("Wrong username or password.")
            return render_template("login.html"), 401
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        u = current_user()
        if u:
            svc.bump_session(conn(), u["id"])
        session.clear()
        return redirect(url_for("login"))


    # ---------------------------------------------------------------- kiosk
    @app.get("/")
    @app.get("/scan")
    def scan_page():
        return render_template("kiosk.html", reader=rules.reader, result_ms=int(w.get("result_seconds", 4) * 1000),
                               refresh_ms=int(float(w.get("live_refresh_seconds", 5)) * 1000),
                               scan_confirm=scan_confirm, build=PAGE_BUILD)

    @app.get("/api/scan/onbreak")
    def api_scan_onbreak():
        """Live list for the public scan page: display name + start time only (allow-list + X-BT)."""
        require_scan_client()
        now = now_fn()
        fmt = w.get("public_name_format", "full")
        return jsonify(now=now.astimezone(timezone.utc).isoformat(), build=PAGE_BUILD, scan_confirm=scan_confirm,
                       warn_min=float(w.get("timer_warn_minutes", 8)),
                       limit_min=rules.limit.total_seconds() / 60,
                       rules=dict(rules.payload(), break_warn_s=int(float(w.get("timer_warn_minutes", 8)) * 60)),
                       # (no used/remaining time: associates must not plan around a bank, IT 11-20)
                       people=svc.public_onbreak(conn(), rules, now, fmt if fmt in ("full", "first_last_initial")
                                                 else "full"))

    @app.get("/kiosk")
    def kiosk_legacy():
        return redirect(url_for("scan_page"))   # old URL with ?k=; the key is no longer used

    @app.post("/api/scan")
    def api_scan():
        require_scan_client()
        code = svc.normalize_code((request.get_json(silent=True) or {}).get("code", ""))
        now = now_fn()
        if code is None:
            metrics.rejected.labels("unknown").inc()
            return jsonify(result="unknown")
        a = svc.lookup_badge(conn(), code)
        conn().commit()
        if a is None:
            metrics.rejected.labels("unknown").inc()
            return jsonify(result="unknown")
        if not a["active"]:
            metrics.rejected.labels("inactive").inc()
            return jsonify(result="inactive", name=f"{a['first_name']} {a['last_name']}")
        res = svc.record(conn(), rules, a["id"], now, "scan")
        if res["result"] == "debounced":
            metrics.rejected.labels("debounced").inc()
        account(res, "scan")
        return jsonify(compat(blocked_hook(res, a["id"], "scan")))

    # ---- B16: scan confirmation window (allow-list + X-BT, no login, no PIN) ----
    def win_enabled():
        require_scan_client()
        return scan_confirm

    def hms(iso_or_ts, secs=True):
        ts = datetime.fromisoformat(iso_or_ts) if isinstance(iso_or_ts, str) else iso_or_ts
        return local(ts).strftime("%-I:%M:%S %p" if secs else "%-I:%M %p")

    def win_view(state):
        if state is None:
            return None
        for r in state["rows"]:
            r["time"] = hms(r["scan_ts"])
        return state

    def win_closed(res: dict) -> dict:
        if res.pop("just_expired", False):
            metrics.scan_windows.labels("expired").inc()
        return res

    def win_body():
        b = request.get_json(silent=True) or {}
        tok = b.get("window")
        return b, tok if isinstance(tok, str) else None

    @app.post("/api/scan/window/add")
    def api_window_add():
        """A badge scan when web.scan_confirm is on: adds the person to this tab's window (nothing recorded yet)."""
        if not win_enabled():
            return jsonify(error="disabled"), 409
        body, tok = win_body()
        code = svc.normalize_code(str(body.get("code", "")))
        now = now_fn()
        a = svc.lookup_badge(conn(), code) if code else None
        conn().commit()
        if a is None:
            metrics.rejected.labels("unknown").inc()
            return jsonify(result="unknown")
        if not a["active"]:
            metrics.rejected.labels("inactive").inc()
            return jsonify(result="inactive", name=f"{a['first_name']} {a['last_name']}")
        res = win_closed(svc.window_add(conn(), rules, tok, a["id"], now, window_s))
        metrics.scan_window_rows.labels(res["result"]).inc()
        blocked_hook(res, a["id"], "scan")
        res["window"] = win_view(res.get("window"))
        return jsonify(res)

    @app.get("/api/scan/window")
    def api_window_get():
        if not win_enabled():
            return jsonify(error="disabled"), 409
        res = win_closed(svc.window_get(conn(), request.args.get("window", ""), now_fn(), window_s))
        res["window"] = win_view(res.get("window"))
        return jsonify(res)

    @app.post("/api/scan/window/remove")
    def api_window_remove():
        if not win_enabled():
            return jsonify(error="disabled"), 409
        body, tok = win_body()
        try:
            row = int(body.get("row"))
        except (TypeError, ValueError):
            abort(400)
        res = win_closed(svc.window_remove(conn(), tok, row, now_fn(), window_s))
        if res.get("removed"):
            metrics.scan_window_rows.labels("removed").inc()
        if res["result"] == "emptied":
            metrics.scan_windows.labels("cancelled").inc()
        res["window"] = win_view(res.get("window"))
        return jsonify(res)

    @app.post("/api/scan/window/cancel")
    def api_window_cancel():
        if not win_enabled():
            return jsonify(error="disabled"), 409
        _, tok = win_body()
        res = svc.window_cancel(conn(), tok, now_fn())
        if res["result"] == "cancelled" and not res.get("already"):
            metrics.scan_windows.labels("cancelled").inc()
            metrics.scan_window_rows.labels("cancelled").inc(res["rows"])
        return jsonify(res)

    @app.post("/api/scan/window/confirm")
    def api_window_confirm():
        """"Yes, send": records everyone at THEIR scan time (method scan, no PIN). Idempotent per window."""
        if not win_enabled():
            return jsonify(error="disabled"), 409
        _, tok = win_body()
        now = now_fn()
        res = win_closed(svc.window_confirm(conn(), rules, tok, now, window_s))
        if res["result"] != "confirmed":
            return jsonify(res)
        if not res["repeat"]:
            metrics.scan_windows.labels("confirmed").inc()
        for r in res["results"]:
            ts = r.pop("scan_ts")
            r["time"] = hms(ts, secs=False)
            if r.get("newer_ts"):
                r["reason"] += " (entry at " + hms(r.pop("newer_ts"), secs=False) + ")"
            if r.pop("_fresh", False):
                ok = r["result"] in ("in", "out")
                metrics.scan_window_rows.labels("recorded" if ok else "skipped").inc()
                if ok:
                    account(r, "scan")
                    metrics.confirm_seconds.observe(max(0, r["confirm_s"]))
                if r.get("blocked"):
                    metrics.blocked_extra.labels("scan").inc()
        if not res["repeat"]:
            log.info("scan window confirmed: rows=%d recorded=%d skipped=%d", len(res["results"]), res["recorded"],
                     res["skipped"])
        return jsonify(res)

    def blocked_hook(res: dict, aid: int, method: str, by: str | None = None) -> dict:
        if res.get("result") == "blocked" or res.get("blocked"):
            metrics.blocked_extra.labels(method).inc()
            log.info("blocked extra break: associate id=%s breaks_taken=%s method=%s%s", aid, res.get("breaks_taken"),
                     method, f" by={by}" if by else "")
        return res

    def compat(res: dict) -> dict:
        """Pages loaded before B15 don't know result 'blocked': give them 'conflict' (shown as NOT RECORDED)."""
        out = scan_payload(res)
        if out.get("result") == "blocked" and request.headers.get("X-BT-Version") != "2":
            out["blocked"] = True
            out["result"] = "conflict"
        return out

    def pin_scope():
        return f"pin:{request.remote_addr}"

    @app.post("/api/kiosk/pin")
    def api_kiosk_pin():
        require_scan_client()
        now = now_fn()
        lu = svc.locked_until(conn(), pin_scope(), now) or svc.locked_until(conn(), "pin:global", now)
        if lu:
            return jsonify(error="locked", seconds=int((lu - now).total_seconds())), 423
        u = svc.verify_pin(conn(), str((request.get_json(silent=True) or {}).get("pin", "")))
        if not u:
            metrics.pin_fail.inc()
            lu = svc.register_fail(conn(), pin_scope(), now)
            lu = svc.register_fail(conn(), "pin:global", now, max_fails=PIN_GLOBAL_MAX, lock=timedelta(minutes=15)) or lu
            if lu:
                return jsonify(error="locked", seconds=int((lu - now).total_seconds())), 423
            return jsonify(error="wrong_pin"), 403
        svc.clear_fails(conn(), pin_scope())
        sid = secrets.token_urlsafe(12)
        with sess_lock:
            for k, v in list(lead_sessions.items()):               # forget old sessions
                if now - v["started"] > session_max * 2:
                    del lead_sessions[k]
            lead_sessions[sid] = {"sid": sid, "uid": u["id"], "username": u["username"], "started": now, "last": now,
                                  "ended": False, "actions": {}}          # actions: undo_id -> receipt (B15)
        # `token` keeps the old single-action flow working for pages loaded before this version
        return jsonify(token=issue_token(u["id"], now), supervisor=u["full_name"] or u["username"],
                       seconds=MANUAL_TOKEN_SECONDS,
                       session=session_signer.dumps({"sid": sid, "uid": u["id"]}),
                       session_seconds=int(session_max.total_seconds()), idle_seconds=int(session_idle.total_seconds()))

    def lead_session(touch: bool = True):
        """Validate X-Kiosk-Session: bound to the PIN user; ends on Done, idle, or the cap. Returns (uid, info)."""
        try:
            data = session_signer.loads(request.headers.get("X-Kiosk-Session", ""), max_age=3600)
        except (BadSignature, SignatureExpired):
            abort(401)
        now = now_fn()
        with sess_lock:
            s = lead_sessions.get(data.get("sid"))
            if (s is None or s["ended"] or s["uid"] != data.get("uid") or now - s["started"] > session_max
                    or now - s["last"] > session_idle):
                if s is not None:
                    s["ended"] = True
                abort(401)
            if touch:
                s["last"] = now
            info = dict(s)
        u = conn().execute("SELECT id FROM bt_user WHERE id=%s AND active", (info["uid"],)).fetchone()
        if not u:
            abort(401)
        g.manual_username = info["username"]
        left = min(session_max - (now - info["started"]), session_idle - (now - info["last"]))
        info["remaining_s"] = max(0, int((session_max - (now - info["started"])).total_seconds()))
        info["idle_left_s"] = max(0, int(left.total_seconds()))
        return info["uid"], info

    @app.get("/api/kiosk/session")
    def api_kiosk_session():
        require_scan_client()
        _, info = lead_session(touch=request.args.get("touch") == "1")     # taps in the session page send touch=1
        return jsonify(remaining_s=info["remaining_s"], idle_left_s=info["idle_left_s"], user=info["username"])

    @app.post("/api/kiosk/session/end")
    def api_kiosk_session_end():
        require_scan_client()
        try:
            data = session_signer.loads(request.headers.get("X-Kiosk-Session", ""), max_age=3600)
            with sess_lock:
                s = lead_sessions.get(data.get("sid"))
                if s and s["uid"] == data.get("uid"):
                    s["ended"] = True
        except (BadSignature, SignatureExpired):
            pass
        return jsonify(ended=True)

    @app.get("/api/kiosk/session/onbreak")
    def api_kiosk_session_onbreak():
        require_scan_client()
        lead_session()
        return jsonify(svc.lead_onbreak(conn(), rules, now_fn()))

    sup_actions: dict = {}           # supervisor page: user id -> {undo_id: action}; undo possible for 10 minutes

    def remember(info, receipt: dict, sup_uid: int | None = None) -> str:
        """Keep what an action changed, in THIS lead session only (or for 10 min for a logged-in supervisor),
        so it can be undone."""
        uid_ = secrets.token_urlsafe(8)
        with sess_lock:
            if sup_uid is not None:
                store = sup_actions.setdefault(sup_uid, {})
                for k, v in list(store.items()):
                    if now_fn() - v["ts"] > timedelta(minutes=10):
                        del store[k]
                store[uid_] = {"receipt": receipt, "done": False, "ts": now_fn()}
            else:
                s = lead_sessions.get(info["sid"]) if info else None
                if s is not None:
                    s["actions"][uid_] = {"receipt": receipt, "done": False}
        return uid_

    def do_batch(uid: int, username: str, info=None, sup_uid: int | None = None):
        body = request.get_json(silent=True) or {}
        action = body.get("action")
        ids = body.get("associate_ids")
        if action not in ("out", "in") or not isinstance(ids, list) or not ids:
            abort(400)
        try:
            ids = [int(i) for i in ids]
        except (TypeError, ValueError):
            abort(400)
        if len(set(ids)) > svc.BATCH_MAX:
            return jsonify(error="too_many", max=svc.BATCH_MAX), 400
        results = svc.batch_record(conn(), rules, uid, action, ids, now_fn())
        for r in results:
            account(r, "manual")
            blocked_hook(r, r["associate_id"], "manual", username)
            receipt = r.pop("_receipt", None)
            if r.get("result") in ("in", "out"):
                r["time"] = local(now_fn()).strftime("%-I:%M %p")
                if receipt and (info is not None or sup_uid is not None):
                    r["undo_id"] = remember(info, receipt, sup_uid)
        n_ok = sum(r["result"] in ("in", "out") for r in results)
        metrics.batch_size.labels(action).observe(len(results))
        log.info("batch: user=%s action=%s people=%d recorded=%d skipped=%d", username, action, len(results), n_ok,
                 len(results) - n_ok)
        return jsonify(action=action, results=results, recorded=n_ok, skipped=len(results) - n_ok)

    @app.post("/api/kiosk/batch")
    def api_kiosk_batch():
        require_scan_client()
        uid, info = lead_session()
        return do_batch(uid, info["username"], info)

    @app.post("/api/kiosk/undo")
    def api_kiosk_undo():
        """Undo actions of THIS lead session (per person, or all of a batch). Refuses when something newer happened."""
        require_scan_client()
        uid, info = lead_session()

        def lookup(u):
            s = lead_sessions.get(info["sid"])
            return s["actions"].get(str(u)) if s else None
        return do_undo(uid, info["username"], lookup)

    @app.post("/api/undo")
    @login_required()
    def api_undo():
        u = current_user()

        def lookup(k):
            a = sup_actions.get(u["id"], {}).get(str(k))
            return a if a and now_fn() - a["ts"] <= timedelta(minutes=10) else None
        return do_undo(u["id"], u["username"], lookup)

    def do_undo(uid: int, username: str, lookup):
        ids = (request.get_json(silent=True) or {}).get("undo_ids")
        if not isinstance(ids, list) or not ids or len(ids) > 50:
            abort(400)
        out = []
        for u in ids:
            with sess_lock:
                act = lookup(u)
            if act is None:
                out.append({"undo_id": u, "result": "refused", "reason": "not an action of this session"}); continue
            if act["done"]:
                out.append({"undo_id": u, "result": "refused", "reason": "already undone"}); continue
            rc = act["receipt"]
            if rc.get("type") == "add":
                r = svc.undo_add_associate(conn(), rc["associate_id"], uid, now_fn())
            else:
                r = svc.undo(conn(), rules, rc, uid, now_fn())
            if r["result"] == "undone":
                act["done"] = True
            elif r.get("reason") == "newer scan":
                r["reason"] = "newer scan at " + local(r.pop("newer_ts")).strftime("%-I:%M %p")
            r["undo_id"] = u
            r["associate_id"] = rc["associate_id"]
            metrics.undo.labels(r["result"]).inc()
            out.append(r)
        n = sum(r["result"] == "undone" for r in out)
        log.info("undo: user=%s actions=%d undone=%d refused=%d", username, len(out), n, len(out) - n)
        return jsonify(results=out, undone=n, refused=len(out) - n)

    def issue_token(uid: int, now: datetime, only: str | None = None) -> str:
        return signer.dumps({"uid": uid, "n": secrets.token_urlsafe(8), "t": now.timestamp(), "only": only})

    def manual_user_from_token(tok: str, consume: str | None, check: str | None = None):
        """PIN token: valid 2 min; any number of searches, at most ONE new associate and ONE out/in mark.
        After the mark it is spent. `only` restricts a follow-up token (issued after a create) to 'mark'."""
        try:
            data = signer.loads(tok or "", max_age=3600)
        except (BadSignature, SignatureExpired):
            abort(401)
        now = now_fn()
        age = now.timestamp() - float(data.get("t", 0))
        _, used = used_nonces.get(data["n"], (now, set()))
        if not 0 <= age <= MANUAL_TOKEN_SECONDS or "mark" in used or (consume and consume in used) \
                or (check and check in used):
            abort(401)
        if data.get("only") and consume != data["only"]:
            abort(401)
        u = conn().execute("SELECT id, username FROM bt_user WHERE id=%s AND active", (data["uid"],)).fetchone()
        if not u:
            abort(401)
        if consume:
            for k, (t, _u) in list(used_nonces.items()):
                if now - t > timedelta(seconds=MANUAL_TOKEN_SECONDS * 2):
                    del used_nonces[k]
            first, acts = used_nonces.get(data["n"], (now, set()))
            used_nonces[data["n"]] = (first, acts | {consume})
        g.manual_username = u["username"]
        return u["id"]

    @app.get("/api/kiosk/search")
    def api_kiosk_search():
        require_scan_client()
        if request.headers.get("X-Kiosk-Session"):
            lead_session()
        else:
            manual_user_from_token(request.headers.get("X-Manual-Token", ""), consume=None)
        return jsonify(svc.search_active(conn(), rules, request.args.get("q", ""), now_fn()))

    def do_manual(uid: int):
        body = request.get_json(silent=True) or {}
        try:
            aid = int(body.get("associate_id"))
        except (TypeError, ValueError):
            abort(400)
        expect = body.get("expect")
        if expect not in ("out", "in"):
            abort(400)
        res = svc.record(conn(), rules, aid, now_fn(), "manual", entered_by=uid, expect=expect)
        account(res, "manual")
        return jsonify(compat(blocked_hook(res, aid, "manual", g.get("manual_username"))))

    @app.post("/api/kiosk/associate")
    def api_kiosk_add_associate():
        """Lead adds a new associate at the scan page (after the PIN). Returns a follow-up token for
        'Mark ON BREAK now' (mark only, 2 min)."""
        require_scan_client()
        tok = request.headers.get("X-Manual-Token", "")
        in_session = bool(request.headers.get("X-Kiosk-Session"))
        sess_info = None
        if in_session:                                       # lead session: several creates allowed (daily cap applies)
            uid, sess_info = lead_session()
        else:
            uid = manual_user_from_token(tok, consume=None, check="create")   # validate; consume only on success
        body = request.get_json(silent=True) or {}
        now = now_fn()
        res = svc.kiosk_create_associate(conn(), rules, uid, str(body.get("first_name", "")),
                                         str(body.get("last_name", "")), body.get("employee_id"), now, tz,
                                         force=bool(body.get("force")), daily_max=create_max)
        code = {"created": 200, "invalid": 400, "cap_reached": 429}.get(res["result"], 409)
        if res["result"] == "created":
            if not in_session:
                manual_user_from_token(tok, consume="create")
            metrics.kiosk_created.inc()
            log.info("kiosk: associate id=%s created by user=%s%s", res["associate"]["id"], g.manual_username,
                     " (despite name match)" if res["forced"] else "")
            if not in_session:
                res["token"] = issue_token(uid, now, only="mark")
                res["seconds"] = MANUAL_TOKEN_SECONDS
            else:
                res["undo_id"] = remember(sess_info, {"type": "add", "associate_id": res["associate"]["id"]})
        elif res["result"] == "cap_reached":
            log.warning("kiosk: user=%s hit the daily cap of %s new associates", g.manual_username, create_max)
        return jsonify(res), code

    @app.post("/api/kiosk/manual")
    def api_kiosk_manual():
        require_scan_client()
        uid = manual_user_from_token(request.headers.get("X-Manual-Token", ""), consume="mark")
        return do_manual(uid)

    # ---------------------------------------------------------------- supervisor
    def parse_shift() -> str | None:
        """?shift=<name>|all; default = the logged-in user's shift (web.user_shifts), else the current shift."""
        s = request.args.get("shift")
        if s == "all":
            return None
        if s in rules.cal.names():
            return s
        if s:
            abort(400)
        u = current_user()
        mine = user_shifts.get(u["username"]) if u else None
        return mine if mine in rules.cal.names() else svc.current_shift(rules, now_fn())[0]

    def parse_day(s: str | None, shift: str | None) -> date:
        try:
            return date.fromisoformat(s) if s else svc.current_shift_date(rules, now_fn(), shift)
        except ValueError:
            abort(400)

    @app.get("/sup")
    @login_required()
    def sup():
        now = now_fn()
        shift = parse_shift()
        d = parse_day(request.args.get("date"), shift)
        cur_name, cur_day = svc.current_shift(rules, now)
        added = svc.kiosk_added_since(conn(), svc.local_day_start(now, tz))
        return render_template("sup.html", day=d, shift=shift, shifts=rules.cal.names(), added_today=added,
                               rows=svc.person_shift_stats(conn(), rules, d, shift, now),
                               bps=rules.breaks_per_shift,
                               onbreak=svc.on_break_now(conn(), rules, now),
                               leaders=svc.manual_leaders(conn(), now), limit=int(rules.limit.total_seconds() // 60),
                               is_current=(d == cur_day and shift in (None, cur_name)))

    @app.get("/api/onbreak")
    @login_required()
    def api_onbreak():
        rows = svc.on_break_now(conn(), rules, now_fn())
        return jsonify([{"name": r["associate"], "since": local(r["start_ts"]).strftime("%-I:%M %p"),
                         "start": r["start_ts"].isoformat(), "minutes": r["minutes"], "over": r["over"],
                         "manual": r["out_method"] == "manual"} for r in rows])

    @app.post("/api/batch")
    @login_required()
    def api_batch():
        u = current_user()
        return do_batch(u["id"], u["username"], sup_uid=u["id"])

    @app.get("/api/sup/onbreak")
    @login_required()
    def api_sup_onbreak():
        return jsonify(svc.lead_onbreak(conn(), rules, now_fn()))

    @app.get("/api/search")
    @login_required()
    def api_search():
        return jsonify(svc.search_active(conn(), rules, request.args.get("q", ""), now_fn()))

    @app.post("/api/manual")
    @login_required()
    def api_manual():
        return do_manual(current_user()["id"])

    @app.get("/sup/export.csv")
    @login_required()
    def export_csv():
        """Per person per shift (IT 11-20): each break's minutes, breaks over 10, minutes over, flags."""
        shift = parse_shift()
        d = parse_day(request.args.get("date"), shift)
        buf = io.StringIO()
        wr = csv.writer(buf)
        wr.writerow(["shift_date", "shift", "associate", "breaks", "break_minutes", "breaks_over_limit", "minutes_over",
                     "longest_min", "flags", "no_return", "manual_entries", "first_break_over_alert", "blocked_attempts"])
        for p in svc.person_shift_stats(conn(), rules, d, shift, now_fn()):
            wr.writerow([d, p["shift_name"], csv_safe(p["associate"]), p["breaks"], "; ".join(p["break_list"]),
                         p["breaks_over"], p["minutes_over"], p["longest_min"], "; ".join(p["flags"]), p["no_return"],
                         p["manual"], "yes" if p["first_over_alert"] else "", p["blocked"]])
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=breaks-summary-{d}-{shift or 'all'}.csv"})

    def csv_safe(v):
        s = "" if v is None else str(v)
        return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s

    @app.get("/sup/export-breaks.csv")
    @login_required()
    def export_breaks_csv():
        """One row per break (detail), with the break number in the shift."""
        shift = parse_shift()
        d = parse_day(request.args.get("date"), shift)
        buf = io.StringIO()
        wr = csv.writer(buf)
        wr.writerow(["shift_date", "shift", "associate", "employee_id", "break_no", "out", "in", "minutes", "status",
                     "over_by_min", "out_method", "in_method", "manual"])
        safe = csv_safe
        for r in svc.shift_breaks(conn(), d, shift, rules):
            manual = "manual" if "manual" in (r["out_method"], r["in_method"]) else ""
            wr.writerow([r["shift_date"], r["shift_name"], safe(r["associate"]), safe(r["employee_id"]), r["break_no"],
                         app.jinja_env.filters["dt"](r["start_ts"]), app.jinja_env.filters["dt"](r["end_ts"]),
                         "" if r["duration_s"] is None else round(r["duration_s"] / 60, 1), r["status"],
                         "" if r["duration_s"] is None else round(rules.excess(r["break_no"], r["duration_s"]) / 60, 1),
                         r["out_method"], r["in_method"] or "", manual])
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=breaks-detail-{d}-{shift or 'all'}.csv"})

    # ---------------------------------------------------------------- admin
    @app.get("/admin/associates")
    @login_required("admin")
    def admin_associates():
        q = request.args.get("q", "")
        inc = request.args.get("inactive") == "1"
        return render_template("admin_associates.html", rows=svc.list_associates(conn(), inc, q), q=q, inactive=inc,
                               new_rows=svc.not_printed_kiosk(conn()))

    @app.post("/admin/associates/add")
    @login_required("admin")
    def admin_add():
        try:
            svc.add_associate(conn(), request.form.get("first_name", ""), request.form.get("last_name", ""),
                              request.form.get("employee_id"), created_by=current_user()["id"], created_via="admin")
            flash("Associate added.")
        except (ValueError, Exception) as e:  # noqa: BLE001 - show the reason (e.g. duplicate employee ID)
            conn().rollback()
            flash(f"Not added: {e if isinstance(e, ValueError) else 'duplicate employee ID?'}")
        return redirect(url_for("admin_associates"))

    @app.post("/admin/associates/import")
    @login_required("admin")
    def admin_import():
        f = request.files.get("file")
        if not f:
            flash("Choose a CSV file."); return redirect(url_for("admin_associates"))
        try:
            r = svc.import_csv(conn(), f.read())
            flash(f"Import: {r['added']} added, {r['skipped']} already existed. " + "; ".join(r["errors"][:5]))
        except ValueError as e:
            conn().rollback(); flash(str(e))
        return redirect(url_for("admin_associates"))

    @app.route("/admin/associates/<int:aid>/edit", methods=["GET", "POST"])
    @login_required("admin")
    def admin_edit(aid):
        if request.method == "POST":
            try:
                svc.update_associate(conn(), aid, request.form.get("first_name", ""), request.form.get("last_name", ""),
                                     request.form.get("employee_id"))
                flash("Saved."); return redirect(url_for("admin_associates"))
            except Exception as e:  # noqa: BLE001
                conn().rollback(); flash(f"Not saved: {e if isinstance(e, ValueError) else 'duplicate employee ID?'}")
        a = conn().execute("SELECT * FROM bt_associate WHERE id=%s", (aid,)).fetchone(); conn().commit()
        if not a:
            abort(404)
        return render_template("admin_edit.html", a=a)

    @app.post("/admin/associates/<int:aid>/active")
    @login_required("admin")
    def admin_active(aid):
        svc.set_active(conn(), aid, request.form.get("active") == "1")
        flash("Badge deactivated: it stops working now." if request.form.get("active") != "1" else "Reactivated.")
        return redirect(url_for("admin_associates", inactive=1))

    @app.post("/admin/associates/<int:aid>/reissue")
    @login_required("admin")
    def admin_reissue(aid):
        svc.reissue_badge(conn(), aid)
        flash("New badge issued. The old QR no longer works. Print the new one.")
        return redirect(url_for("badges", id=aid))

    @app.get("/admin/badges")
    @login_required("admin")
    def badges():
        ids = [int(i) for i in request.args.getlist("id") if i.isdigit()]
        if ids:
            rows = conn().execute("SELECT * FROM bt_associate WHERE active AND id = ANY(%s) ORDER BY last_name, first_name",
                                  (ids,)).fetchall()
        else:
            rows = conn().execute("SELECT * FROM bt_associate WHERE active ORDER BY last_name, first_name").fetchall()
        conn().commit()
        cards = [{"id": r["id"], "name": f"{r['first_name']} {r['last_name']}", "emp": r["employee_id"],
                  "svg": qr_svg(r["badge_token"], 46)} for r in rows]
        return render_template("badges.html", cards=cards, reader=rules.reader,
                               ids=",".join(str(c["id"]) for c in cards))

    @app.get("/qr")
    def find_qr():
        """B19: NO login (IT 12-14, Example Site network only like every route): anyone finds one associate's badge QR by first/last name or Position ID
        (accent- and case-insensitive, every word must match). Shows it big on screen; Ctrl+P prints only the badges."""
        import unicodedata

        def fold(v):
            v = unicodedata.normalize("NFKD", str(v or "")).encode("ascii", "ignore").decode().lower()
            return " ".join(v.split())
        q = (request.args.get("q") or "").strip()[:60]
        cards, more = [], 0
        if q:
            words = fold(q).split()
            rows = conn().execute("SELECT id, first_name, last_name, employee_id, badge_token FROM bt_associate "
                                  "WHERE active ORDER BY last_name, first_name").fetchall()
            conn().commit()
            hits = [r for r in rows
                    if all(w in fold(f"{r['first_name']} {r['last_name']} {r['employee_id'] or ''}") for w in words)]
            more = max(0, len(hits) - 12)
            cards = [{"name": f"{r['first_name']} {r['last_name']}", "emp": r["employee_id"],
                      "svg": qr_svg(r["badge_token"], 46)} for r in hits[:12]]
            u = current_user()
            log.info("qr lookup by %s: %d match(es)", u["username"] if u else f"anonymous {request.remote_addr}", len(hits))
        return render_template("find_qr.html", q=q, cards=cards, more=more, reader=rules.reader)

    @app.post("/admin/badges/printed")
    @login_required("admin")
    def badges_printed():
        """Called by the sheet's afterprint event (or its 'Mark as printed' button)."""
        raw = request.form.get("ids") or (request.get_json(silent=True) or {}).get("ids", "")
        ids = [int(x) for x in str(raw).split(",") if x.strip().isdigit()]
        n = svc.mark_printed(conn(), ids, now_fn())
        if request.is_json:
            return jsonify(marked=n)
        flash(f"{n} badge(s) marked as printed.")
        return redirect(url_for("admin_associates"))

    # ---------------------------------------------------------------- admin corrections + pilot report (B15)
    def parse_local(v: str | None):
        if not v:
            return None
        try:
            return datetime.fromisoformat(v).replace(tzinfo=tz)
        except ValueError:
            raise svc.CorrectionError("time not understood")

    @app.get("/admin/corrections")
    @login_required("admin")
    def corrections():
        now = now_fn()
        d = parse_day(request.args.get("date"), "all") if request.args.get("date") else svc.current_shift_date(rules, now)
        q = request.args.get("q", "")
        aid = request.args.get("aid", type=int)
        found = svc.list_associates(conn(), True, q)[:30] if q else []
        person = conn().execute("SELECT * FROM bt_associate WHERE id=%s", (aid,)).fetchone() if aid else None
        conn().commit()
        detail = svc.day_detail(conn(), rules, aid, d) if person else None
        return render_template("admin_corrections.html", day=d, q=q, found=found, person=person, detail=detail,
                               limit=int(rules.limit.total_seconds() // 60))

    @app.post("/admin/corrections/<int:bid>/<what>")
    @login_required("admin")
    def correction_action(bid, what):
        now = now_fn()
        f = request.form
        try:
            if what == "delete":
                svc.admin_delete_break(conn(), rules, bid, current_user()["id"], f.get("reason", ""), now)
            elif what == "edit":
                svc.admin_edit_break(conn(), rules, bid, parse_local(f.get("start")), parse_local(f.get("end")),
                                     current_user()["id"], f.get("reason", ""), now)
            elif what == "close":
                svc.admin_close_break(conn(), rules, bid, parse_local(f.get("end")), current_user()["id"], f.get("reason", ""), now)
            else:
                abort(404)
            flash("Saved. The change is in the audit list below.")
            log.info("correction: admin=%s action=%s break=%s", current_user()["username"], what, bid)
        except (svc.CorrectionError, TypeError) as e:
            conn().rollback()
            flash(f"Not saved: {e}")
        return redirect(url_for("corrections", date=f.get("date"), aid=f.get("aid")))

    @app.get("/admin/pilot")
    @login_required("admin")
    def pilot():
        now = now_fn()
        d = parse_day(request.args.get("date"), "all") if request.args.get("date") else svc.current_shift_date(rules, now)
        days = max(1, min(31, request.args.get("days", 1, type=int)))
        reports = [svc.pilot_report(conn(), rules, d - timedelta(days=i), now) for i in range(days)]
        return render_template("admin_pilot.html", reports=reports, day=d, days=days)

    @app.get("/admin/users")
    @login_required("admin")
    def admin_users():
        return render_template("admin_users.html", users=svc.list_users(conn()))

    @app.post("/admin/users/add")
    @login_required("admin")
    def admin_user_add():
        try:
            svc.create_user(conn(), request.form.get("username", ""), request.form.get("password", ""),
                            request.form.get("role", "supervisor"), request.form.get("full_name", ""))
            flash("User created.")
        except Exception as e:  # noqa: BLE001
            conn().rollback(); flash(f"Not created: {e if isinstance(e, ValueError) else 'username taken?'}")
        return redirect(url_for("admin_users"))

    @app.post("/admin/users/<int:uid>/<what>")
    @login_required("admin")
    def admin_user_change(uid, what):
        try:
            if what == "password":
                svc.set_password(conn(), uid, request.form.get("password", ""))
            elif what == "pin":
                pin = request.form.get("pin", "").strip()
                svc.set_pin(conn(), uid, pin or None)
            elif what == "active":
                if uid == current_user()["id"] and request.form.get("active") != "1":
                    raise ValueError("you cannot deactivate yourself")
                svc.set_user_active(conn(), uid, request.form.get("active") == "1")
            else:
                abort(404)
            flash("Saved.")
        except ValueError as e:
            conn().rollback(); flash(str(e))
        return redirect(url_for("admin_users"))

    # ---------------------------------------------------------------- B17 daily reports (HR data: login + roles)
    from pathlib import Path
    from . import report as rep
    rep_cfg = rep.settings(cfg)
    rep_dir = Path(rep_cfg["dir"])
    rep_roles = set(rep_cfg["roles"]) or {"admin"}
    app.jinja_env.globals["can_reports"] = lambda u: bool(u) and u["role"] in rep_roles

    def reports_required(f):
        @functools.wraps(f)
        def inner(*a, **kw):
            u = current_user()
            if u is not None and u["role"] not in rep_roles:
                abort(403)
            return f(*a, **kw)
        return login_required()(inner)

    rep_public = bool(rep_cfg.get("public_daily", False))

    def daily_access(f):
        """Daily report pages: public on the Example Site network when [reports] public_daily = true (IT 2026-11-23),
        otherwise the same login + roles as everything else. All history / CSV always stay behind login."""
        if rep_public:
            return f
        return reports_required(f)

    def who() -> str:
        u = current_user()
        return f"user id {u['id']}" if u else f"anonymous {request.remote_addr}"

    def report_file(day: str) -> Path:
        if not rep.DATE_RE.match(day or ""):
            abort(404)
        p = rep_dir / f"{day}.html"
        if not p.is_file():
            abort(404)
        return p

    @app.get("/reports")
    @daily_access
    def reports():
        return render_template("reports_index.html", days=rep.list_summaries(rep_dir) if rep_dir.is_dir() else [])

    def history_args():
        now = now_fn()
        last = rep.default_day(rules, now) + timedelta(days=1)          # include the running workday
        def day(v, dflt):
            try:
                return date.fromisoformat(v) if v else dflt
            except ValueError:
                return dflt
        first = rep.first_day(conn(), rules) or last
        d0 = day(request.args.get("from"), first)
        d1 = day(request.args.get("to"), last)
        if d1 < d0:
            d0, d1 = d1, d0
        q = (request.args.get("q") or "").strip()[:60]
        return now, d0, d1, q, first, last

    @app.get("/reports/all")
    @reports_required
    def reports_all():
        now, d0, d1, q, first, last = history_args()
        rows = rep.history(conn(), rules, cfg, d0, d1, now, q)
        log.info("all-history viewed by user id %s (%s..%s, %d rows)", current_user()["id"], d0, d1, len(rows))
        cap = 3000
        return render_template("reports_all.html", rows=rows[:cap], total=len(rows), cap=cap, d0=d0, d1=d1, q=q,
                               first=first, last=last, mmss=rep._mmss,
                               n_test=sum("test" in r["kinds"] for r in rows), n_fix=sum("fix" in r["kinds"] for r in rows))

    @app.get("/reports/all.csv")
    @reports_required
    def reports_all_csv():
        now, d0, d1, q, _, _ = history_args()
        rows = rep.history(conn(), rules, cfg, d0, d1, now, q)
        buf = io.StringIO()
        wr = csv.writer(buf)
        wr.writerow(["workday", "associate", "employee_id", "break_no", "shift", "start", "end", "minutes", "over_by_min",
                     "status", "method", "lead", "flags"])
        for r in rows:
            wr.writerow([r["date"], csv_safe(r["name"]), csv_safe(r["emp"]), r["no"] or "", r["shift"],
                         r["start"].strftime("%Y-%m-%d %H:%M:%S") if r["start"] else "",
                         r["end"].strftime("%Y-%m-%d %H:%M:%S") if r["end"] else "",
                         f"{r['dur_s'] / 60:.2f}" if r["dur_s"] is not None else "", f"{r['over_s'] / 60:.2f}" if r["over_s"] else "0",
                         r["state"], r["method"], csv_safe(r["lead"]), csv_safe("; ".join(r["flags"]))])
        log.info("all-history CSV downloaded by user id %s (%s..%s, %d rows)", current_user()["id"], d0, d1, len(rows))
        return Response(buf.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": f'attachment; filename="break-history-{d0}-to-{d1}.csv"'})

    @app.get("/reports/latest")
    @daily_access
    def report_latest():
        days = rep.list_summaries(rep_dir) if rep_dir.is_dir() else []
        if not days:
            flash("No report yet. The first one is written at 03:30.")
            return redirect(url_for("reports"))
        return redirect(url_for("report_day", day=days[0]["date"]))

    @app.get("/reports/<day>")
    @daily_access
    def report_day(day):
        page = report_file(day).read_text(encoding="utf-8")
        bar = (f'<nav class="appbar"><a href="{url_for("reports")}">&larr; All reports</a>'
               f'<a class="btn" href="{url_for("report_download", day=day)}">Download HTML</a>'
               f'<a href="{url_for("sup")}">Supervisor page</a></nav>')
        page = page.replace(rep.APP_BAR, bar, 1)
        g.csp = rep.csp_for(page)
        log.info("report %s viewed by %s", day, who())
        return Response(page, mimetype="text/html")

    @app.get("/reports/<day>/download")
    @daily_access
    def report_download(day):
        data = report_file(day).read_bytes()
        log.info("report %s downloaded by %s", day, who())
        return Response(data, mimetype="text/html", headers={
            "Content-Disposition": f'attachment; filename="break-report-{day}.html"'})

    return app
