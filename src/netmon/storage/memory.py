"""In-memory sample store.

Good enough to get the dashboard running. Everything is gone when the process
exits and there's no retention limit, so memory grows without bound. Phase 5
replaces this with TimescaleDB.
"""

import pandas as pd

COLUMNS = ["ts", "node", "metric", "label", "value"]


class MemoryStore:
    def __init__(self):
        self._rows = []

    def append(self, samples):
        self._rows.extend(samples)

    def __len__(self):
        return len(self._rows)

    def frame(self):
        return pd.DataFrame(self._rows, columns=COLUMNS)

    def series(self, node, metric, label=""):
        df = self.frame()
        sel = df[(df.node == node) & (df.metric == metric) & (df.label == label)]
        return sel.set_index("ts")["value"].astype(float)
