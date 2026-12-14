"""In-memory sample store.

Good enough for tests and a quick look at the dashboard. Everything is gone
when the process exits and nothing is ever pruned. For anything that runs
for longer, use storage/postgres.py, which has the same methods.
"""

import pandas as pd

COLUMNS = ["ts", "node", "metric", "label", "value"]
ALERT_COLUMNS = ["detector", "node", "metric", "label", "opened_at", "closed_at", "score", "value"]


class MemoryStore:
    def __init__(self):
        self._rows = []
        self._alerts = []

    def append(self, samples):
        self._rows.extend(samples)

    def __len__(self):
        return len(self._rows)

    def frame(self, since=None):
        df = pd.DataFrame(self._rows, columns=COLUMNS)
        return df if since is None else df[df.ts >= since]

    def series(self, node, metric, label=""):
        df = self.frame()
        sel = df[(df.node == node) & (df.metric == metric) & (df.label == label)]
        return sel.set_index("ts")["value"].astype(float)

    def open_alert(self, detector, node, metric, label, opened_at, score, value=None):
        self._alerts.append({"detector": detector, "node": node, "metric": metric, "label": label,
                             "opened_at": opened_at, "closed_at": None, "score": score, "value": value})

    def close_alert(self, detector, node, metric, label, closed_at, peak):
        for a in self._alerts:
            if (a["detector"], a["node"], a["metric"], a["label"]) == (detector, node, metric, label) \
                    and a["closed_at"] is None:
                a["closed_at"], a["score"] = closed_at, max(a["score"], peak)

    def alerts(self, open_only=False):
        rows = [a for a in self._alerts if not open_only or a["closed_at"] is None]
        return pd.DataFrame(rows, columns=ALERT_COLUMNS)
