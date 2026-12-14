"""PostgresStore against a real database. Skipped unless NETMON_PG_DSN is
set (`docker compose up -d` gives you one, see docker-compose.yml).

Each test gets its own schema, dropped afterwards, so this is safe to run
against a database that already holds real data.
"""

import os
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from netmon.storage.postgres import PostgresStore

DSN = os.environ.get("NETMON_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="NETMON_PG_DSN not set")

T0 = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def store():
    schema = f"netmon_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        s = PostgresStore(make_conninfo(DSN, options=f"-c search_path={schema}"))
        try:
            yield s
        finally:
            s.close()
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


def sample(k, metric="cpu_5s", value=4.0, label=""):
    return {"ts": T0 + timedelta(seconds=30 * k), "node": "R1", "metric": metric, "label": label, "value": value}


def test_round_trip(store):
    store.append([sample(k, value=float(k)) for k in range(5)])
    store.append([sample(0, "if_up", 1, "GigabitEthernet0/0")])
    assert len(store) == 6
    s = store.series("R1", "cpu_5s")
    assert s.tolist() == [0.0, 1.0, 2.0, 3.0, 4.0]
    assert s.index[0] == T0
    assert store.series("R1", "if_up", "GigabitEthernet0/0").tolist() == [1.0]
    df = store.frame(since=T0 + timedelta(seconds=90))
    assert sorted(df.value) == [3.0, 4.0]


def test_empty_append_is_fine(store):
    store.append([])
    assert len(store) == 0


def test_prune(store):
    store.append([sample(k) for k in range(10)])
    assert store.prune(T0 + timedelta(seconds=30 * 4)) == 4
    assert len(store) == 6


def test_alert_lifecycle(store):
    store.open_alert("ewma", "R2", "if_up", "GigabitEthernet0/0", T0, 10.0, 0)
    assert len(store.alerts(open_only=True)) == 1
    store.close_alert("ewma", "R2", "if_up", "GigabitEthernet0/0", T0 + timedelta(minutes=5), 12.0)
    a = store.alerts()
    assert a.closed_at.notna().all() and a.score.iloc[0] == 12.0
    assert store.alerts(open_only=True).empty
