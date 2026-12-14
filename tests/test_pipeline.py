"""The live pipeline has to behave like what Phase 2 evaluated, or the
evaluation numbers don't describe the thing that's actually running."""

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from netmon.detection import ewma, profiles
from netmon.evaluation import harness
from netmon.pipeline import LiveDetector, Pipeline, simulated, to_json
from netmon.storage.memory import MemoryStore

T0 = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)


def feed(det, node, metric, values, label="", start=T0):
    events = []
    for k, v in enumerate(values):
        s = {"ts": start + timedelta(seconds=30 * k), "node": node, "metric": metric,
             "label": label, "value": v}
        events += det.observe([s])
    return events


@pytest.mark.parametrize("kind,values", [
    ("delta", [5, 7, 7, 2, 9, 30]),
    ("reset", [100, 130, 160, 10, 40, 5]),
    ("raw", [1, 0, 1, 1]),
])
def test_online_transform_matches_batch(kind, values):
    det = LiveDetector()
    from netmon.pipeline import _Series
    cfg = det.cfg
    st = _Series(cfg["metrics"]["cpu_5s"], cfg["ewma"], 3, 2, 2)
    online = [det._transform(st, kind, float(v)) for v in values]
    assert online == profiles.transform(kind, values).tolist()


def test_link_down_alerts_on_the_poll_and_clears():
    det = LiveDetector()
    ev = feed(det, "R2", "if_up", [1] * 30 + [0] * 4 + [1] * 4, label="GigabitEthernet0/0")
    assert [e["event"] for e in ev] == ["alert_open", "alert_close"]
    assert ev[0]["ts"] == T0 + timedelta(seconds=30 * 30)


def test_backup_window_is_muted_open_and_close():
    det = LiveDetector()
    night = datetime(2026, 11, 3, 1, 0, tzinfo=timezone.utc)
    # An hour of quiet, then a CPU jump right at 02:00 on the backup router.
    values = [5.0] * 120 + [55.0] * 20 + [5.0] * 20
    assert feed(det, "R1", "cpu_5s", values, start=night) == []
    # Same thing on a router with no window does alert.
    assert any(e["event"] == "alert_open" for e in feed(LiveDetector(), "R2", "cpu_5s", values, start=night))


def test_unknown_metric_is_ignored():
    assert feed(LiveDetector(), "R1", "something_new", [1, 2, 3]) == []


def test_jsonl_line_is_plain_json():
    line = to_json({"ts": T0, "node": "R1", "metric": "cpu_5s", "label": "", "value": 4})
    assert line == '{"ts": "2026-11-02T09:00:00+00:00", "node": "R1", "metric": "cpu_5s", "label": "", "value": 4}'


def test_pipeline_writes_alerts_to_the_store():
    class OnePoll:
        def __init__(self):
            self.k = 0

        def poll_once(self, ts=None):
            self.k += 1
            v = 1 if self.k <= 25 else 0
            return [{"ts": T0 + timedelta(seconds=30 * self.k), "node": "R4", "metric": "poll_ok",
                     "label": "", "value": v}]

    store = MemoryStore()
    pipe = Pipeline(OnePoll(), store, LiveDetector())
    for _ in range(30):
        pipe.cycle()
    assert len(store) == 30
    a = store.alerts(open_only=True)
    assert list(a.node) == ["R4"] and list(a.metric) == ["poll_ok"]


@pytest.mark.sim
def test_live_alerts_match_the_evaluated_detector():
    store = MemoryStore()
    simulated(1, store)
    df = store.frame()
    cfg = profiles.load()

    series, scores = {}, {}
    for key, grp in df.groupby(["node", "metric", "label"]):
        ts = np.array([t.timestamp() for t in grp.ts], dtype=np.int64)
        series[key] = (ts, grp.value.to_numpy(dtype=float))
        prof, ew = cfg["metrics"][key[1]], cfg["ewma"]
        v = profiles.transform(prof["transform"], series[key][1])
        scores[key] = profiles.directional(
            ewma.score(v, ew["alpha"], prof["floor"], ew["warmup_polls"], ew["hold_z"], ew["hold_max"]),
            prof["direction"])
    batch = {(k, int(o)) for k, o, _, _ in harness.all_episodes(series, scores, cfg["live"]["threshold"], cfg)}
    live = {((a.node, a.metric, a.label), int(a.opened_at.timestamp())) for a in store.alerts().itertuples()}
    assert live == batch
    assert len(live) > 10  # the faults on day 1 really did alert
