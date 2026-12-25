import os
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
PGDATA = os.environ.get("BT_TEST_PGDATA", "/tmp/break-tracker-pgdata")


@pytest.fixture(scope="session")
def pg():
    import pgserver
    srv = pgserver.get_server(PGDATA, cleanup_mode=None)
    srv.psql("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='bt_grafana') "
             "THEN CREATE ROLE bt_grafana LOGIN PASSWORD 'test-only'; END IF; END $$;")
    srv.psql("ALTER ROLE bt_grafana SET default_transaction_read_only = on;")
    return srv


@pytest.fixture
def dsn(pg):
    """A fresh empty database per test, owned by postgres (stands in for role breaktracker)."""
    name = "bt_" + uuid.uuid4().hex[:8]
    pg.psql(f"CREATE DATABASE {name};")
    base = pg.get_uri()
    host = base.split("host=")[1]
    yield f"postgresql://postgres:@/{name}?host={host}", f"postgresql://bt_grafana:@/{name}?host={host}"
    pg.psql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE);")


@pytest.fixture
def cfg():
    from breaktracker import config
    c = config._merge(config.DEFAULTS, {})
    return c
