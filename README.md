# Break Tracker

> Generic version of a system I built and run at work. Company names, addresses, hostnames, accounts and keys are examples: change them for your own network.

A small web app that times short breaks with QR badges. People scan their badge when they leave and when they return; leads see who is out, and a report is made every night.

- **Scan page:** full-screen page for a break-room screen with a USB scanner. A short window confirms or undoes a scan.
- **Lead pages:** open breaks, badge printing, find a badge by name.
- **Admin pages:** people, users, and corrections with a reason and an audit trail.
- **Reports:** daily report and trends, plus a Grafana dashboard and Prometheus metrics.
- **Privacy:** it stores a name or ID, the scan time and the reader, and deletes old records on a schedule.

**Built with:** Python, Flask, waitress, PostgreSQL, systemd timers, nftables, Grafana.

## Run the tests
```bash
pip install flask==3.0.2 waitress psycopg[binary] prometheus-client requests qrcode pypng pytest pgserver pyyaml
python -m pytest -q tests      # starts its own temporary PostgreSQL
```

## Install
1. PostgreSQL 16 database (UTF8), then the files in `deploy/sql/` in order.
2. Copy `config/config.example.toml` to `/etc/break-tracker/config.toml` and edit it.
3. Install the units in `deploy/systemd/` and adapt `deploy/nftables-break-tracker.nft` to your network.
