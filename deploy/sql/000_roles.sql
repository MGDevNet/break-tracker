-- Run ONCE as the postgres superuser on monitor-metrics (NEEDS APPROVAL).
-- Separate database + roles; the zabbix database is not touched.
--   sudo -u postgres psql -v grafana_pw="'<from 1Password>'" -f 000_roles.sql
CREATE ROLE breaktracker LOGIN;                       -- collector; peer auth over the unix socket, no password
CREATE ROLE bt_grafana LOGIN PASSWORD :grafana_pw;    -- Grafana, read-only, TCP 127.0.0.1 (scram)
-- UTF8 explicitly: an LXC with LANG=C initialises the cluster as SQL_ASCII (broke logins on CT 106, 2026-11-20).
CREATE DATABASE breaktracker OWNER breaktracker ENCODING 'UTF8'
    LC_COLLATE 'C.UTF-8' LC_CTYPE 'C.UTF-8' TEMPLATE template0;
\connect breaktracker
REVOKE ALL ON DATABASE breaktracker FROM PUBLIC;
GRANT CONNECT ON DATABASE breaktracker TO breaktracker, bt_grafana;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO bt_grafana;
ALTER ROLE bt_grafana SET default_transaction_read_only = on;
ALTER ROLE bt_grafana CONNECTION LIMIT 10;
-- SELECT on bt_break ONLY is granted by the collector itself when it creates the schema
-- (see 001_schema.sql); bt_scan and bt_meta stay invisible to Grafana.
