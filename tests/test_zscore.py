import numpy as np
import pandas as pd

from netmon.detection.zscore import detect, detect_all, rolling_zscore


def noisy(n=60, seed=0, level=20.0, spread=1.0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-10-31", periods=n, freq="30s")
    return pd.Series(level + rng.normal(0, spread, n), index=idx)


def test_spike_is_critical():
    s = noisy()
    s.iloc[50] = 40
    hits = detect(s)
    assert s.index[50] in set(hits.ts)
    assert hits.set_index("ts").loc[s.index[50], "severity"] == "critical"


def test_nothing_before_min_periods():
    s = noisy()
    s.iloc[3] = 500
    assert detect(s, min_periods=10).empty or s.index[3] not in set(detect(s).ts)


def test_step_on_flat_series_is_one_poll_late():
    # I expected this to never alert. It does alert, just late: the first
    # down sample has a flat history (std 0, skipped), then the 0 itself
    # gets into the window and the next sample scores. Pinning the behaviour
    # down so a change to it shows up.
    idx = pd.date_range("2026-10-31", periods=40, freq="30s")
    s = pd.Series([1.0] * 30 + [0.0] * 10, index=idx)  # interface goes down at 30
    hits = detect(s)
    assert idx[30] not in set(hits.ts)
    assert hits.ts.iloc[0] == idx[31]
    assert hits.severity.iloc[0] == "critical"
    # and once the window is mostly zeros it stops complaining
    assert idx[39] not in set(hits.ts)


def test_flat_series_gives_no_score():
    idx = pd.date_range("2026-10-31", periods=30, freq="30s")
    assert rolling_zscore(pd.Series(1.0, index=idx)).isna().all()


def test_detect_all_tags_rows_with_their_series():
    s = noisy()
    s.iloc[45] = 60
    frame = pd.DataFrame({"ts": s.index, "node": "R1", "metric": "cpu_5s", "label": "", "value": s.values})
    out = detect_all(frame)
    assert set(out.node) == {"R1"} and set(out.metric) == {"cpu_5s"}


def test_detect_all_empty_frame_shape():
    frame = pd.DataFrame(columns=["ts", "node", "metric", "label", "value"])
    assert list(detect_all(frame).columns) == ["node", "metric", "label", "ts", "value", "z", "severity"]
