from __future__ import annotations

import os
import tomllib
from pathlib import Path

DEFAULTS = {
    "source": {"type": "mock"},
    "collector": {"poll_seconds": 30, "overlap_seconds": 120,
                  "initial_lookback_minutes": 30, "identity": "name"},
    "pairing": {"cap_minutes": 60, "debounce_seconds": 30,
                "limit_minutes": 10, "alert_minutes": 15},
    # Placeholder shift times: TBD from IT (2026-11-20). First matching shift wins.
    "shifts": {"timezone": "America/New_York",
               "shift": [{"name": "morning", "start": "05:00", "end": "15:00", "grace_minutes": 30},
                         {"name": "afternoon", "start": "15:00", "end": "01:00", "grace_minutes": 60}]},
    "store": {"dsn": "postgresql:///breaktracker?host=/var/run/postgresql"},
    "metrics": {"listen": "127.0.0.1", "port": 9469},
    "retention": {"days": 90},
    # IT 11-20 (final): 2 SEPARATE breaks of 10 min per person per shift. No bank, no carry-over.
    # A break over 10 = over by (duration - 10); a 3rd+ break is over as a whole. (allowance_minutes is ignored.)
    "rules": {"breaks_per_shift": 2, "break_minutes": 10,
              # a 3rd break is BLOCKED (nothing recorded); warn on the 2nd break if the 1st lasted > 11 min
              "block_extra_breaks": True, "first_break_alert_minutes": 11,
              # count the 2-break limit per associate per workday (shift_date), ignoring the shift name; "shift" = per shift
              "limit_scope": "day"},
    # B17 daily report (IT 11-23): HR data -> served only by this app behind login, never on the open :8080 site.
    "reports": {"dir": "/var/lib/break-tracker/reports", "roles": ["admin", "supervisor"], "keep_days": 0,
                "repeat_days": 7, "repeat_min_days": 2, "manual_lead_threshold": 15, "undo_lead_threshold": 3},
    "mock": {"associates": 40, "seed": 53024, "reader": "DRY Break Room"},
    "unifi": {},
    "web": {"listen": "127.0.0.1", "port": 8080, "reader": "DRY Break Room kiosk",
            # Example Site internal ranges (VLAN 50 lab, 10 office, 20 packing are all inside 10.0.0.0/16)
            "allowed_networks": ["10.0.0.0/16", "127.0.0.1/32"], "metrics_allow": ["127.0.0.1/32"],
            "result_seconds": 4, "secure_cookies": False, "behind_proxy": False,
            "secret_key_env": "BT_SECRET_KEY",
            "kiosk_create_daily_max": 10,
            "public_name_format": "full",                 # live list on the scan page: "full" or "first_last_initial"
            "timer_warn_minutes": 8,                      # amber from 8 min, red over pairing.limit_minutes
            "live_refresh_seconds": 5,
            "lead_session_seconds": 180, "lead_session_idle_seconds": 60,
            # B16 (IT 11-20): a scan opens a confirmation window; "Yes, send" records (no PIN). false = instant scan
            "scan_confirm": True, "confirm_window_seconds": 120,
            "idle_minutes": 30, "max_session_hours": 12, "refresh_keeps_alive": True,
            "user_shifts": {"inbound": "morning", "outbound": "afternoon"}},
}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load(path: str | None = None) -> dict:
    path = path or os.environ.get("BREAKTRACKER_CONFIG", "/etc/break-tracker/config.toml")
    cfg = DEFAULTS
    if path and Path(path).exists():
        with open(path, "rb") as f:
            cfg = _merge(DEFAULTS, tomllib.load(f))
    # env overrides useful for tests / one-off runs
    if os.environ.get("BREAKTRACKER_DSN"):
        cfg = _merge(cfg, {"store": {"dsn": os.environ["BREAKTRACKER_DSN"]}})
    days = int(cfg["retention"]["days"])
    if days < 1:
        raise ValueError("retention.days must be >= 1")
    return cfg
