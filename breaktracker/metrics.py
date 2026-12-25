"""Prometheus metrics. NO associate names or IDs in any label (only `reader`)."""
from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, disable_created_metrics

disable_created_metrics()  # no *_created series

BUCKETS = (300, 480, 600, 720, 900, 1200, 1800, 2700, 3600)


class Metrics:
    def __init__(self, registry: CollectorRegistry | None = None):
        r = self.registry = registry or CollectorRegistry()
        self.on_break_now = Gauge("breaktracker_on_break_now", "Associates currently on break (open, within cap)", ["reader"], registry=r)
        self.over_limit_now = Gauge("breaktracker_on_break_over_limit_now", "Open breaks longer than the break limit (default 10 min)", ["reader"], registry=r)
        self.over_alert_now = Gauge("breaktracker_on_break_over_alert_now", "Open breaks longer than the alert threshold (default 15 min)", ["reader"], registry=r)
        self.breaks = Counter("breaktracker_breaks", "Completed breaks (out + in scan)", ["reader"], registry=r)
        self.breaks_over = Counter("breaktracker_breaks_over_limit", "Completed breaks longer than the limit", ["reader"], registry=r)
        self.no_return = Counter("breaktracker_no_return", "Breaks flagged 'no return scan' (open longer than the cap)", ["reader"], registry=r)
        self.duration = Histogram("breaktracker_break_duration_seconds", "Completed break duration", ["reader"], buckets=BUCKETS, registry=r)
        self.scans = Counter("breaktracker_scans", "New scans stored", ["source"], registry=r)
        self.poll_errors = Counter("breaktracker_poll_errors", "Failed poll cycles", ["source"], registry=r)
        self.last_success = Gauge("breaktracker_last_poll_success_timestamp_seconds", "Unix time of last good poll", ["source"], registry=r)
        self.retention_days = Gauge("breaktracker_retention_days", "Configured retention (days)", registry=r)
