"""UniFi Access developer API source (UDM Pro running UniFi Access, port 12445).

!!! TO VERIFY AGAINST THE REAL DEVICE !!!
Everything marked TO VERIFY below is an assumption from the published UniFi Access
API docs, NOT checked against the G3 Fingerprint in hub-less/log-only mode:
  * endpoint  POST /api/v1/developer/system/logs?page_num=N&page_size=M
              body {"topic": <topic>, "since": <epoch s>, "until": <epoch s>}
  * response  {"code": "SUCCESS", "data": {"hits": [...]}, "pagination": {...}}
  * hit       {"@timestamp": ..., "_source": {"actor": {...}, "event": {...},
               "authentication": {...}, "target": [{"type", "display_name"}, ...]}}
  * which topic / event.type a hub-less G3 Fingerprint scan produces.
Run `python -m breaktracker probe` on the server once the token exists: it prints the
key structure with values redacted, so the paths below can be confirmed or fixed in
config without code changes.

Privacy: parse_hit() keeps ONLY associate (name or ID), timestamp and reader name.
Everything else in the hit (credential type, device IDs, biometrics metadata) is
dropped immediately and never logged.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from ..models import Scan

DEFAULTS = {
    "host": "",
    "port": 12445,
    "token_env": "UNIFI_ACCESS_TOKEN",
    "ca_file": "",            # pin the UDM Pro cert (preferred) ...
    "verify_tls": True,       # ... or set false for the self-signed cert (pilot only)
    "path": "/api/v1/developer/system/logs",   # TO VERIFY
    "topic": "all",                              # TO VERIFY (maybe "door_openings")
    "page_size": 100,
    "timeout_seconds": 10,
    "event_types": [],        # TO VERIFY; empty = accept any event type
    "accept_results": [],     # TO VERIFY; empty = accept any result (log-only reader may not say ACCESS)
    "actor_types": ["user"],  # TO VERIFY; drop admin/system events
    "reader_target_types": ["device", "UAH", "UA-G3-FINGERPRINT"],  # TO VERIFY
    "readers": [],            # reader display names to keep; empty = all
    "actor_id_field": "alternate_id",  # TO VERIFY: where the employee ID lives
}


def _get(d, *path):
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def parse_ts(v) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        v = v / 1000 if v > 1e11 else v      # ms or s epoch
        return datetime.fromtimestamp(v, tz=timezone.utc)
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            return None
    return None


class UnifiSource:
    name = "unifi"

    def __init__(self, cfg: dict, identity: str = "name"):
        self.cfg = {**DEFAULTS, **cfg}
        self.identity = identity
        self._session = None

    # ---- parsing (pure, unit-tested) ----
    def parse_hit(self, hit: dict) -> Scan | None:
        c = self.cfg
        src = hit.get("_source", hit)
        actor = src.get("actor") or {}
        event = src.get("event") or {}
        if c["actor_types"] and actor.get("type") not in c["actor_types"]:
            return None
        if c["event_types"] and event.get("type") not in c["event_types"]:
            return None
        if c["accept_results"] and event.get("result") not in c["accept_results"]:
            return None
        if self.identity == "name":
            who = actor.get("display_name")
        else:
            who = actor.get(c["actor_id_field"]) or actor.get("id")
        reader = None
        for t in src.get("target") or []:
            if t.get("type") in c["reader_target_types"]:
                reader = t.get("display_name")
                break
        ts = parse_ts(event.get("published")) or parse_ts(hit.get("@timestamp"))
        if not who or not reader or ts is None:
            return None
        if c["readers"] and reader not in c["readers"]:
            return None
        return Scan(ts=ts, associate=str(who).strip(), reader=str(reader).strip())

    # ---- network ----
    def _sess(self):
        import requests
        if self._session is None:
            tok = os.environ.get(self.cfg["token_env"], "")
            if not tok:
                raise RuntimeError(f"env {self.cfg['token_env']} is empty (token goes in /etc/break-tracker/env)")
            if not self.cfg["host"]:
                raise RuntimeError("unifi.host is not set")
            s = requests.Session()
            s.headers.update({"Authorization": f"Bearer {tok}", "Accept": "application/json"})
            s.verify = self.cfg["ca_file"] or bool(self.cfg["verify_tls"])
            self._session = s
        return self._session

    def fetch_raw(self, since: datetime, until: datetime) -> list[dict]:
        c = self.cfg
        url = f"https://{c['host']}:{c['port']}{c['path']}"
        hits: list[dict] = []
        page = 1
        while True:
            r = self._sess().post(url, params={"page_num": page, "page_size": c["page_size"]},
                                  json={"topic": c["topic"], "since": int(since.timestamp()),
                                        "until": int(until.timestamp())},
                                  timeout=c["timeout_seconds"])
            r.raise_for_status()
            body = r.json()
            if body.get("code") not in (None, "SUCCESS"):
                raise RuntimeError(f"UniFi API code={body.get('code')} msg={body.get('msg')}")
            batch = _get(body, "data", "hits") or []
            hits.extend(batch)
            if len(batch) < c["page_size"] or page >= 50:
                return hits
            page += 1

    def fetch(self, since: datetime, until: datetime) -> list[Scan]:
        out = [s for s in (self.parse_hit(h) for h in self.fetch_raw(since, until)) if s]
        return sorted(out)


def redact_structure(obj, depth=0):
    """Key structure with values replaced by their type; keeps a few non-personal enums."""
    keep = {"type", "result", "topic", "code"}
    if isinstance(obj, dict):
        return {k: (v if k in keep and isinstance(v, str) else redact_structure(v, depth + 1))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_structure(obj[0], depth + 1)] if obj else []
    return type(obj).__name__
