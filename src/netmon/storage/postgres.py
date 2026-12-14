"""PostgreSQL storage for samples and alerts.

Same interface as MemoryStore (append / frame / series / len), so the
dashboard and the pipeline don't care which one they've got.

The layout is one narrow table, one row per (time, node, metric, label).
It's the shape the poller already produces, and adding a metric doesn't
need a migration. Volume for scale: six routers make about 150 series, so
432,000 rows a day, roughly 15 million a month. Plain Postgres with one
composite index handles that fine. The plan said TimescaleDB, and that's
the next step if retention or downsampling ever needs to be cheap (see the
README for why it was dropped for now).

Writes go through COPY, not INSERT. A poll cycle is ~150 rows, and COPY
does that in one round trip.
"""

import pandas as pd
import psycopg

from netmon.storage.memory import COLUMNS

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts      timestamptz      NOT NULL,
    node    text             NOT NULL,
    metric  text             NOT NULL,
    label   text             NOT NULL DEFAULT '',
    value   double precision NOT NULL
);
-- Every read is "one series over a time range", so that's the index.
CREATE INDEX IF NOT EXISTS samples_series_ts ON samples (node, metric, label, ts);
-- And retention deletes by time alone.
CREATE INDEX IF NOT EXISTS samples_ts ON samples (ts);

CREATE TABLE IF NOT EXISTS alerts (
    id         bigserial PRIMARY KEY,
    detector   text             NOT NULL,
    node       text             NOT NULL,
    metric     text             NOT NULL,
    label      text             NOT NULL DEFAULT '',
    opened_at  timestamptz      NOT NULL,
    closed_at  timestamptz,
    score      double precision NOT NULL,
    value      double precision
);
CREATE INDEX IF NOT EXISTS alerts_open ON alerts (node, metric, label) WHERE closed_at IS NULL;
"""


class PostgresStore:
    def __init__(self, dsn):
        # autocommit: every append is its own transaction, so a crash loses
        # at most the cycle in flight.
        self.conn = psycopg.connect(dsn, autocommit=True)
        self.conn.execute(SCHEMA)

    def close(self):
        self.conn.close()

    def append(self, samples):
        if not samples:
            return
        with self.conn.cursor() as cur, cur.copy(
                "COPY samples (ts, node, metric, label, value) FROM STDIN") as cp:
            for s in samples:
                cp.write_row((s["ts"], s["node"], s["metric"], s["label"], float(s["value"])))

    def __len__(self):
        return self.conn.execute("SELECT count(*) FROM samples").fetchone()[0]

    def frame(self, since=None):
        q, args = f"SELECT {', '.join(COLUMNS)} FROM samples", ()
        if since is not None:
            q, args = q + " WHERE ts >= %s", (since,)
        rows = self.conn.execute(q + " ORDER BY ts", args).fetchall()
        return pd.DataFrame(rows, columns=COLUMNS)

    def series(self, node, metric, label=""):
        rows = self.conn.execute(
            "SELECT ts, value FROM samples WHERE node = %s AND metric = %s AND label = %s ORDER BY ts",
            (node, metric, label)).fetchall()
        return pd.Series([v for _, v in rows], index=pd.DatetimeIndex([t for t, _ in rows], name="ts"),
                         dtype=float, name="value")

    def prune(self, before):
        """Drop samples older than `before`. Returns how many went."""
        return self.conn.execute("DELETE FROM samples WHERE ts < %s", (before,)).rowcount

    # -- alerts ------------------------------------------------------------

    def open_alert(self, detector, node, metric, label, opened_at, score, value=None):
        return self.conn.execute(
            "INSERT INTO alerts (detector, node, metric, label, opened_at, score, value) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (detector, node, metric, label, opened_at, float(score), value)).fetchone()[0]

    def close_alert(self, detector, node, metric, label, closed_at, peak):
        self.conn.execute(
            "UPDATE alerts SET closed_at = %s, score = greatest(score, %s) "
            "WHERE detector = %s AND node = %s AND metric = %s AND label = %s AND closed_at IS NULL",
            (closed_at, float(peak), detector, node, metric, label))

    def alerts(self, open_only=False):
        q = "SELECT detector, node, metric, label, opened_at, closed_at, score, value FROM alerts"
        if open_only:
            q += " WHERE closed_at IS NULL"
        rows = self.conn.execute(q + " ORDER BY opened_at").fetchall()
        return pd.DataFrame(rows, columns=["detector", "node", "metric", "label",
                                           "opened_at", "closed_at", "score", "value"])
