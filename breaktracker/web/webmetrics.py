"""Prometheus metrics for the web app: same names as the collector, NO names in labels."""
from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter
from prometheus_client.core import GaugeMetricFamily

from ..metrics import Metrics


class WebMetrics(Metrics):
    def __init__(self, gauge_fn):
        super().__init__(CollectorRegistry())
        r = self.registry
        # gauges are computed from the DB at scrape time (correct after restarts)
        for g in (self.on_break_now, self.over_limit_now, self.over_alert_now):
            r.unregister(g)
        self.manual = Counter("breaktracker_manual_entries", "Out/in entries typed by a supervisor (lost/damaged badge)",
                              ["reader", "direction"], registry=r)
        self.rejected = Counter("breaktracker_badge_rejected", "Scans rejected", ["reason"], registry=r)
        self.kiosk_created = Counter("breaktracker_kiosk_associates_created", "New associates added by a lead at the scan page",
                                     registry=r)
        from prometheus_client import Histogram
        self.batch_size = Histogram("breaktracker_batch_size", "People per lead batch action (send to break / back to work)",
                                    ["action"], buckets=(1, 2, 3, 5, 8, 12, 16, 20), registry=r)
        self.blocked_extra = Counter("breaktracker_blocked_extra_break", "Break attempts refused: breaks_per_shift already taken",
                                     ["method"], registry=r)
        self.undo = Counter("breaktracker_undo", "Undo requests in lead sessions", ["result"], registry=r)
        # B16 scan confirmation window
        self.scan_windows = Counter("breaktracker_scan_windows", "Scan confirmation windows closed, by outcome",
                                    ["outcome"], registry=r)
        self.scan_window_rows = Counter("breaktracker_scan_window_rows", "Rows in scan confirmation windows, by what happened",
                                        ["result"], registry=r)
        self.confirm_seconds = Histogram("breaktracker_scan_confirm_seconds", "Seconds from a badge scan to its confirmation",
                                         buckets=(5, 10, 20, 30, 45, 60, 90, 120), registry=r)
        self.pin_fail = Counter("breaktracker_kiosk_pin_failures", "Wrong supervisor PINs at the kiosk", registry=r)
        r.register(_DbGauges(gauge_fn))


class _DbGauges:
    def __init__(self, fn):
        self.fn = fn

    def collect(self):
        vals = self.fn()     # {"reader": str, "on": n, "over": n, "alert": n, "manual_shift": n}
        specs = [("breaktracker_on_break_now", "Associates currently on break (open, within cap)", "on"),
                 ("breaktracker_on_break_over_limit_now", "Open breaks longer than the break limit", "over"),
                 ("breaktracker_on_break_over_alert_now", "Open breaks longer than the alert threshold", "alert"),
                 ("breaktracker_manual_entries_current_shift", "Manual out/in entries in the current shift", "manual_shift"),
                 ("breaktracker_breaks_over_limit_current_shift", "Breaks longer than break_minutes (10) this shift, running ones included", "breaks_over"),
                 ("breaktracker_people_over_limit_current_shift", "People with any break over 10 min or a 3rd+ break this shift", "people_flagged"),
                 ("breaktracker_extra_breaks_current_shift", "Breaks beyond breaks_per_shift (3rd+) this shift", "extra_breaks")]
        for name, doc, k in specs:
            g = GaugeMetricFamily(name, doc, labels=["reader"])
            g.add_metric([vals["reader"]], vals[k])
            yield g

    def describe(self):
        return []
