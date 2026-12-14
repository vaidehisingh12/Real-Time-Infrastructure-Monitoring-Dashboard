"""Rolling z-score detector: the Phase 0 baseline. Nothing live uses it any
more (that's ewma.py). It stays so the Phase 2 evaluation can show what the
replacement fixed, scored the same way.

For each point, compare it to the mean and std of the previous `window`
points. Two or more std away is a warning, three or more is critical.

A known weak spot, left alone until the evaluation can measure it: when the
history is perfectly flat (if_up sitting at 1, the neighbour count sitting at
2) the std is 0 and z can't be computed, so that point is skipped. An
interface going down therefore isn't flagged on the poll where it happens.
It's flagged on the next one, once the 0 is in the window, and the alert
fades again as the window fills up with zeros. So it's one poll late and
temporary. In the Phase 2 evaluation it caught 2 of the 11 faults.
"""

import pandas as pd

WARN_Z = 2.0
CRIT_Z = 3.0


def rolling_zscore(series, window=20, min_periods=10):
    # shift(1) so a point isn't part of its own baseline. Without it a big
    # spike drags the mean towards itself and partly hides itself.
    prior = series.shift(1).rolling(window, min_periods=min_periods)
    mean, std = prior.mean(), prior.std()
    z = (series - mean) / std
    return z.where(std > 0)


def detect(series, window=20, min_periods=10, warn=WARN_Z, crit=CRIT_Z):
    """Rows of anomalies: ts, value, z, severity."""
    z = rolling_zscore(series, window, min_periods)
    hits = z[z.abs() >= warn]
    return pd.DataFrame({
        "ts": hits.index,
        "value": series.loc[hits.index].values,
        "z": hits.values.round(2),
        "severity": ["critical" if abs(v) >= crit else "warning" for v in hits.values],
    })


def detect_all(frame, **kw):
    """Run detect() over every (node, metric, label) series in a store frame."""
    out = []
    for (node, metric, label), grp in frame.groupby(["node", "metric", "label"]):
        s = grp.set_index("ts")["value"].astype(float).sort_index()
        found = detect(s, **kw)
        if not found.empty:
            found.insert(0, "label", label)
            found.insert(0, "metric", metric)
            found.insert(0, "node", node)
            out.append(found)
    if not out:
        return pd.DataFrame(columns=["node", "metric", "label", "ts", "value", "z", "severity"])
    return pd.concat(out, ignore_index=True)
